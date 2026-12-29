"""DUBAI LIFE strand for the LATEST ticker and the TOP STORY slot: positive stories about living in Dubai.

Sources are listed in config/lifestyle.json: public YouTube channel feeds (Atom, no API key), direct RSS
feeds and Google News RSS searches. A channel whose feed is refused is read from YouTube's official API. All are fetched in parallel; a failing source is reported in
"sources" and never stops the run. A Google search that keeps being refused falls back to Bing News.

A headline is kept only when it
  - is about Dubai or the UAE (a Dubai place, landmark or brand counts; so does any headline from a
    Dubai-only source such as Time Out Dubai or Global Village, unless it names a place abroad);
  - has a positive cue (opens, new, first, world's, record, best, festival, beach, family, guide ...);
  - has no negative cue (accident, fire, fine, ban, delay, price hike, war ...; "fine dining" is fine)
    and is not about costs, rules, business deals, property sales or celebrity gossip;
  - is not clickbait or an advert, and is at most 14 days old.
Titles are tidied (publisher tails, emoji, hashtags, channel names, long titles cut at a natural
break), near-duplicates are merged, and each item gets a theme, a tone (1-5, how uplifting) and the
Dubai area it names, if any. Items are sorted by tone, then date.

Only the headline, publisher, link and date are kept. Never article body text.

Run:  python -I pipeline/lifestyle.py [--debug]   (--debug adds every dropped headline and why)
"""
from __future__ import annotations

import datetime as dt
import re
import sys
import threading
import time
import urllib.error
import urllib.parse
from concurrent.futures import ThreadPoolExecutor, wait
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
# fetch() sends common.UA, the honest generic client name; nothing else identifies us to the sources.
from common import (CONFIG, bing_news, clean, fetch, google_news, iso, load_json, norm_title,  # noqa: E402
                    now_dubai, parse_feed, strip_source_suffix, youtube_channel)

CONFIG_FILE = CONFIG / "lifestyle.json"
DEFAULTS = {"total": 30, "per_source": 4, "per_theme": 8, "max_google": 15, "min_youtube": 6, "max_age_days": 14,
            "workers": 8, "google_slots": 6, "timeout": 15, "deadline": 36, "max_len": 120, "min_len": 18}
THEMES = ("events", "outdoors", "food", "culture", "rankings", "transport", "tourism", "family", "sport", "openings")
ACCEPT = "application/rss+xml, application/atom+xml, application/xml, text/xml, */*"


def _rx(ci: str, cs: str = "") -> list[re.Pattern]:
    """Whole-word patterns: `ci` case-insensitive, `cs` (acronyms) case-sensitive."""
    out = [re.compile(r"\b(?:%s)\b" % ci, re.I)] if ci else []
    if cs:
        out.append(re.compile(r"\b(?:%s)\b" % cs))
    return out


def _any(pats: list[re.Pattern], text: str) -> re.Match | None:
    for p in pats:
        m = p.search(text)
        if m:
            return m
    return None


# ---------------------------------------------------------------- places and relevance

# Dubai areas, longest first so "Palm Jumeirah" wins over "Jumeirah". (canonical name, pattern).
# Names in AMBIGUOUS also exist elsewhere ("downtown", "city walk"): they name the place of a headline
# that is already about Dubai, but never make a headline about Dubai on their own.
AMBIGUOUS = {"Downtown Dubai", "City Walk", "La Mer", "Dubai Festival City", "Dubai Sports City", "Motor City",
             "Town Square", "Dubai Design District", "Global Village", "Al Wasl", "Business Bay", "Meydan"}
AREAS: list[tuple[str, str]] = sorted([
    ("Downtown Dubai", r"downtown(?: dubai)?"), ("Dubai Marina", r"dubai marina|marina walk"),
    ("JBR", r"jbr|jumeirah beach residence"), ("Palm Jumeirah", r"palm jumeirah"),
    ("Jumeirah", r"jumeirah"), ("Business Bay", r"business bay"), ("DIFC", r"difc"), ("Deira", r"deira"),
    ("Bur Dubai", r"bur dubai"), ("Al Fahidi", r"al fahidi"), ("Al Seef", r"al seef"),
    ("Dubai Creek Harbour", r"(?:dubai )?creek harbour"), ("Dubai Creek", r"dubai creek"),
    ("Dubai Hills", r"dubai hills"), ("Al Barsha", r"al barsha"), ("JLT", r"jlt|jumeirah lake towers"),
    ("JVC", r"jvc|jumeirah village circle"), ("Mirdif", r"mirdif"), ("Al Quoz", r"al quoz"),
    ("Karama", r"al karama|karama"), ("Satwa", r"satwa"), ("Umm Suqeim", r"umm suqeim"), ("Al Sufouh", r"al sufouh"),
    ("Bluewaters", r"bluewaters(?: island)?"), ("La Mer", r"la mer"), ("Kite Beach", r"kite beach"),
    ("City Walk", r"city walk"), ("Al Wasl", r"al wasl"), ("Hatta", r"hatta"), ("Dubai South", r"dubai south"),
    ("Expo City", r"expo city(?: dubai)?"), ("Dubai Festival City", r"(?:dubai )?festival city"),
    ("Al Khawaneej", r"al khawaneej|khawaneej"), ("Al Mamzar", r"al mamzar|mamzar"),
    ("Dubai Silicon Oasis", r"dubai silicon oasis|silicon oasis"), ("Dubai Sports City", r"dubai sports city|sports city"),
    ("Motor City", r"motor city"), ("Arabian Ranches", r"arabian ranches"), ("Damac Hills", r"damac hills"),
    ("Meydan", r"meydan"), ("Al Qudra", r"al qudra"), ("Dubailand", r"dubailand"), ("Jebel Ali", r"jebel ali"),
    ("Dubai Harbour", r"dubai harbour"), ("Emaar South", r"emaar south"), ("Emaar Beachfront", r"emaar beachfront"),
    ("Port Rashid", r"port rashid|mina rashid"), ("Zabeel", r"zabeel|za'abeel"), ("Al Jaddaf", r"al jaddaf|jaddaf"),
    ("Dubai Design District", r"dubai design district|d3"), ("Al Habtoor City", r"al habtoor city"),
    ("Ras Al Khor", r"ras al khor"), ("Town Square", r"town square"), ("Tilal Al Ghaf", r"tilal al ghaf"),
    ("Dubai Islands", r"dubai islands|deira islands"), ("Al Rigga", r"al rigga|rigga"), ("Oud Metha", r"oud metha"),
    ("Al Khail", r"al khail"), ("Nad Al Sheba", r"nad al sheba"), ("Global Village", r"global village"),
    ("Sheikh Zayed Road", r"sheikh zayed road"), ("Al Ghurair", r"al ghurair"), ("Al Karama", r"al karama"),
    ("Dubai Investments Park", r"dubai investments? park"), ("Al Warqa", r"al warqa"), ("Al Barari", r"al barari"),
], key=lambda a: -len(a[0]))
AREA_RX = [(name, re.compile(r"\b(?:%s)\b" % pat, re.I)) for name, pat in AREAS]
AREA_SURE = [(name, rx) for name, rx in AREA_RX if name not in AMBIGUOUS]

# Dubai itself: the city, its landmarks, brands and services.
DUBAI_CORE = _rx(
    r"dubai|dubai's|dxb|burj khalifa|burj al arab|museum of the future|ain dubai|miracle garden|"
    r"atlantis the (?:palm|royal)|expo city|dubai mall|mall of the emirates|motiongate|legoland dubai|img worlds|"
    r"dubai opera|coca-cola arena|alserkal|dubai frame|dubai parks|kite beach|bluewaters|al seef|al fahidi|"
    r"jumeirah|deira|palm jumeirah|meydan|emirates airline|flydubai|emaar|meraas|brand dubai|visit dubai|"
    r"dubai calendar|dubai fitness challenge|dubai shopping festival|dubai run|dubai metro|dubai tram|nol card|"
    r"emirates skycargo|kidzania dubai|ski dubai",
    r"RTA|DEWA|DIFC|DSF|DFC|JLT|JVC|DXB|DWC|DWTC|Global Village")
# The whole country: good news for Dubai residents too.
NATIONAL = _rx(r"uae|uae's|emirat(?:es|i|is)|united arab emirates|eid al etihad", r"UAE")
# The other emirates: kept, but ranked a step below the same news about Dubai.
OTHER_EMIRATES = _rx(r"abu dhabi|al wathba|hudayriyat|liwa|shees|sharjah|ajman|ras al[- ]khaimah|fujairah|umm al[- ]quwain|al ain|jebel jais|"
                     r"saadiyat|yas island|louvre abu dhabi|guggenheim abu dhabi|al marjan|khor fakkan|"
                     r"etihad airways|etihad rail|liwa|zayed international|al wathba|barakah", r"RAK")
DUBAI = DUBAI_CORE + NATIONAL + OTHER_EMIRATES
MONEY = re.compile(r"(?<!\w)(?:dhs?|aed|usd|us\$|\$|\u00a3|\u20ac)\s?\d[\d,.]*\s?(?:k|m|bn|million|billion)?\b", re.I)
# Places abroad: a Dubai-only source still needs a UAE name when one of these appears.
ABROAD = _rx(
    r"india|indian|pakistan\w*|china|chinese|japan\w*|korea\w*|london|paris|new york|america\w*|britain|british|"
    r"england|france|french|italy|italian|spain|spanish|germany|german|switzerland|swiss|st moritz|thailand|bali|"
    r"maldives|sri lanka\w*|egypt\w*|lebanon|lebanese|turkey|t\u00fcrkiye|istanbul|saudi\w*|riyadh|jeddah|qatar\w*|doha|"
    r"oman\w*|muscat|bahrain\w*|kuwait\w*|goa|kerala|mumbai|delhi|singapore\w*|hong kong|australia\w*|canada|"
    r"mexico|brazil\w*|africa\w*|ethiopia\w*|europe\w*|tokyo|miami|boston|cape town|warsaw|philippines|manila|"
    r"nepal\w*|geneva|morocc\w*|greece|greek|cyprus|georgia|armenia|azerbaijan|russia\w*|ukrain\w*|iraq\w*|jordan",
    r"US|USA|UK|EU")

# ---------------------------------------------------------------- tone filters

POSITIVE = _rx(
    r"opens?|opened|opening|now open|re-?opens?|re-?opening|new|newest|launch(?:es|ed|ing)?|unveil(?:s|ed|ing)?|"
    r"debut(?:s|ed)?|first|first-ever|world's|worlds|record(?:s|ed)?|record-breaking|best|top|ranked|ranks|ranking|"
    r"awards?|award-winning|wins|winner|winners|won|festivals?|celebrat\w*|free|returns?|returning|seasons?|"
    r"seasonal|beach(?:es)?|parks?|family|families|dining|museums?|guides?|things to do|fireworks|drone shows?|"
    r"festive|christmas|new year|nye|attractions?|exhibitions?|gardens?|concerts?|heritage|brunch(?:es)?|"
    r"restaurants?|cafes?|chefs?|picnics?|camping|kids|magic|magical|adventures?|explore|discover|fun|"
    r"beautiful|stunning|spectacular|iconic|fountain|lights|light shows?|performances?|tribute|orchestra|"
    r"pavilions?|memories|winter|days out|weekend|eid al etihad|national day|tree lighting|countdown|"
    r"celebrations?|highlights|now in|coming to|arrives?|welcomes?|hosts?|host|views?|milestones?|success\w*|"
    r"holidays?|days off|long weekend|perform(?:s|ing|ance|ances)?|live at|sings?|comedy|comedians?|shows?|"
    r"night out|unforgettable|dazzling|incredible|sunsets?|wellness|pop-ups?|stars?|champions?|unbeaten|"
    r"air taxis?|flying taxis?|drones?|driverless|self-driving|reefs?|marine life|wildlife|species|"
    r"sustainab\w*|biggest|largest|tallest|longest|bigger|expands?|expansion|upgrade[sd]?|transform\w*|"
    r"boost\w*|faster|smart|future|innovat\w*|sold-out|sell-out|thousands|growing|bringing|brings|rides?|"
    r"rising|favourites?|favorites?|delight\w*|joy|happy|kindness|volunteers?|charity|donat\w*")

# Spec cues plus their usual company. Whole words and plurals; "fine dining" is masked out first.
NEGATIVE = _rx(
    r"accidents?|crash(?:es|ed|ing)?|deaths?|dead|die[sd]?|dying|kill(?:s|ed|ing|er|ers)?|fires?|blaze|"
    r"flood(?:s|ed|ing)?|warn(?:s|ed|ing|ings)?|fine[sd]?|penalt(?:y|ies)|bans?|banned|banning|arrest\w*|scam\w*|"
    r"fraud\w*|closures?|closed|closes|closing|shut|shuts|shutdown|delay(?:s|ed)?|jams?|congestion|injur\w*|"
    r"price hikes?|hikes?|cost of living|expensive|wars?|strikes?|protests?|recession|layoffs?|laid off|"
    r"postpone\w*|cancel\w*|suspend\w*|evacuat\w*|collapse\w*|drown\w*|missing|stab\w*|murder\w*|court|jail\w*|"
    r"prison\w*|sentenced|lawsuit|victims?|tragic\w*|tragedy|mourn\w*|funeral|outages?|disrupt\w*|chaos|traffic|"
    r"diversions?|standstill|speed limits?|speed buffer|radars?|black points|honking|storms?|rain|rains|rainfall|"
    r"weather|fog|alerts?|urge[sd]?|avoid|iran\w*|israel\w*|gaza|missiles?|attacks?|explosions?|tensions?|"
    r"conflict|hormuz|plunge\w*|slump\w*|declin\w*|crisis|shortages?|worst|danger\w*|risks?|illegal|violat\w*|"
    r"crackdown|hoax|fake|virus|outbreak|disease|cancer|police|drugs?|smuggl\w*|deport\w*|abuse\w*|harass\w*|"
    r"controvers\w*|backlash|slams?|blasts?|criticis\w*|lose|loses|losing|lost|fail\w*|struggl\w*|panic\w*|"
    r"fear\w*|threat\w*|sick|illness|flu|algae|mosquito\w*|casinos?|gambling|betting|cyber\w*|problems?|"
    r"glitch\w*|emergenc\w*|drills?|nuclear|won't|wont|will not|no longer|cannot|can't|not return\w*|"
    r"ends? .{0,25}streak|snaps? .{0,25}streak|overtak\w*|dethron\w*|knocked off|scare\w*|hazard\w*|"
    r"pollution|heat ?wave|sandstorm|dust|haze|quake|earthquake|tremor|showers|winds|rough seas|forecast|"
    r"temperatures?|cooler|urgent|advisory")
FINE_OK = re.compile(r"\bfine[- ](?:dining|diner|diners|art|arts|wine|wines|jewell?ery|food|cuisine|chocolate)\b", re.I)
COSTS_RULES = _rx(
    r"laws?|rules?|regulations?|visas?|licen[cs]e[sd]?|licensing|permits?|parking|salik|tolls?|fees?|prices?|"
    r"priced|pricing|costs?|costly|bills?|insurance|tax(?:es)?|vat|budget|salar(?:y|ies)|exams?|inspections?|"
    r"registration|number plates?|plate auction|e-?invoicing|deadline|compliance|refunds?|savings|grocer(?:y|ies)|"
    r"crore|lakh|money|cheap|cheapest|afford\w*|budget-friendly|starts? from|starting from|from just|for just|"
    r"for only|drivers?|driving|motorists?|cashless|cash payments?|shared housing|renting|cents|tariffs?|"
    r"detect\w*|colourings?|colorings?|additives?|prequalification|treatment plant|attestation|documents?")
BUSINESS = _rx(
    r"conference|summit|forum|congress|exhibitors?|b2b|crypto\w*|bitcoin|blockchain|vara|ipo|shares|stocks?|"
    r"investors?|investments?|revenues?|profits?|earnings|mou|memorandum|fintech|startups?|joint venture|"
    r"appoint\w*|preferred bidder|rebates?|agentic|tenders?|contracts?|contractors?|gitex|gdp|sovereign|sukuk|"
    r"bonds?|funding|valuation|acquisitions?|acquires|mergers?|stake|deals?|partnership|agreement|"
    r"free zones?|business|businesses|companies|company|corporate|entrepreneur\w*|hiring|jobs|recruit\w*|"
    r"get hired|employees|workforce|economy|economic")
PROPERTY = _rx(
    r"off-?plan|real estate|propert(?:y|ies)|homes|villas?|apartments?|townhouses?|penthouses?|residences|"
    r"residential|handover|handing over|construction (?:update|progress)|sq ?ft|square feet|megaprojects?|"
    r"masterplans?|master plan|plots?|for sale|mortgages?|tenants?|landlords?|rents?|rental\w*|buyers?")
GOSSIP = _rx(
    r"cos(?:y|ies) up|cozies up|flaunts?|bikini|husband|wife|girlfriend|boyfriend|pregnan\w*|divorce\w*|affair|"
    r"steamy|sizzl\w*|influencers?|tiktok\w*|onlyfans|reacts?|spills|feud|rumou?rs?|box office|trailer|"
    r"review round-?up|spoiler\w*|bollywood|hollywood|netflix|dating|single in dubai|manifestation|horoscopes?|"
    r"zodiac|makeup|skincare|haul|morning routine|grwm|lottery|jackpot|big ticket|mahzooz|emirates draw")
ADVERT = _rx(
    r"sponsored|partner content|promo(?:tion)? codes?|discount\w*|% off|per ?cent off|giveaway|giving away|"
    r"we'?re giving|raffle|prize draw|cashback|zero (?:transfer )?fees|special offers?|offers?|shop now|book now|"
    r"buy now|black friday|white friday|brands for less|sale|clearance|coupons?|vouchers?|win a|could win|"
    r"buy (?:&|and) win|grand prize|prizes?")
CLICKBAIT = _rx(
    r"you won'?t believe|won'?t believe|shocking|shocked|jaw[- ]dropping|insane|unbelievable|omg|gone wrong|"
    r"exposed|the truth about|truth of|reality of|must watch|wait for it|mind[- ]blowing|you need to see|"
    r"never coming back|fleeing|is it (?:still )?worth|honest review|crazy|craziest|secret|nobody tells|"
    r"no one tells|locals never|what happened|caught on camera|goes viral|viral|you need to know before|"
    r"gagged|mera dil|not clickbait|but wait|wait until you see|wait till you see|you'll never guess|"
    r"breaking news")
CLICKBAIT_MARKS = re.compile("!!|\\?!|!\\?|\u203c|\u2049|[\U0001F631\U0001F92F\U0001F633\U0001F632\U0001F640\U0001F62D\U0001F622]")
# Acronyms and brands that are written in capitals without shouting.
ACRONYMS = {"UAE", "DXB", "DWC", "RTA", "DSF", "DFC", "JBR", "JLT", "JVC", "DIFC", "NYE", "UK", "USA", "US", "AED",
            "GCC", "NYC", "EXPO", "IMG", "VIP", "F1", "NBA", "UFC", "PFL", "AI", "BBQ", "4K", "8K", "DWTC", "UNESCO",
            "MOTF", "KSA", "RAK", "DEWA", "ICC", "FIFA", "LPM", "CEO", "DJ", "TV", "II", "III", "IV", "XL", "XXL",
            "SALT", "LIV", "COP", "ATP", "WTA", "PGA", "DP", "MGM", "IKEA", "LEGO", "KFC", "Q1", "Q2", "Q3", "Q4",
            "GITEX", "FC", "CBD", "SUV", "EV", "NFT", "QR", "OK", "PM", "AM", "THE"}

# ---------------------------------------------------------------- tone and theme

WOW = _rx(
    r"world'?s (?:first|largest|tallest|biggest|longest|best|deepest|highest|most|leading|cleanest|safest)|"
    r"world first|world records?|guinness|record[- ]breaking|first[- ]ever|first[- ]of[- ]its[- ]kind|"
    r"(?:largest|biggest|longest|tallest)[- ]ever|ranked|ranks|ranking|"
    r"named (?:the )?(?:world'?s|best|top|safest|cleanest|happiest)|safest|cleanest|happiest|most liveable|"
    r"best cit(?:y|ies)|top cit(?:y|ies)|number one|no\.? ?1|consecutive year|year in a row|tops")
JOY = _rx(
    r"opens?|opened|opening|now open|re-?opens?|grand opening|unveil\w*|launch(?:es|ed|ing)?|debut\w*|"
    r"celebrat\w*|festivals?|fireworks|drone shows?|free|returns?|awards?|award-winning|wins|winner|milestone|"
    r"records?|stunning|magical|spectacular|first|"
    r"new (?:\w+ ){0,2}(?:park|parks|beach|beaches|line|stations?|museum|attraction|trail|track|island|landmark|"
    r"bridge|route|lagoon|garden|library|district|hub|terminal|metro|tram)")
NICE = _rx(
    r"new|seasons?|beach(?:es)?|parks?|family|families|kids|children|dining|restaurants?|museums?|guides?|"
    r"things to do|weekend|winter|festive|christmas|new year|nye|art|arts|culture|heritage|brunch(?:es)?|cafes?|"
    r"chefs?|picnics?|desert|gardens?|attractions?|exhibitions?|concerts?|sunset|best|top|favourites?|views?")
UTILITY = _rx(r"what you need to know|need to know|how to|what to know|things to know|explained|here's how|"
              r"here's what|full list|answers|schedule|timings|tips")

THEME_RX: list[tuple[str, list[re.Pattern]]] = [
    ("rankings", _rx(r"ranked|ranks|ranking|rankings|index|named (?:the )?(?:world'?s|best|top|safest|cleanest|"
                     r"happiest)|safest|cleanest|happiest|most liveable|liveable|best cit(?:y|ies)|top cit(?:y|ies)|"
                     r"world'?s best|best airlines?|best airports?|tops")),
    ("transport", _rx(r"metro|tram|blue line|route 2020|air taxis?|flying taxis?|nol|abra|ferry|water taxi|buses|"
                      r"bus routes?|driverless|autonomous|robotaxis?|etihad rail|rail|railway|trains?|cycling track|"
                      r"bike lanes?|bridges?|airport|terminal|airlines?|flights?|aircraft|pilots?|stations?",
                      r"RTA|DXB|DWC")),
    ("food", _rx(r"restaurants?|dining|brunch(?:es)?|chefs?|michelin|cafes?|caf\u00e9|bakery|bakeries|foodies?|food|"
                 r"dish(?:es)?|menu|burgers?|pizza|sushi|coffee|breakfast|dinner|lunch|eats?|bars?|bistro|iftar|"
                 r"karak|chocolate|desserts?|steakhouse|kitchen|cuisine|tasting|sandwich(?:es)?")),
    ("sport", _rx(r"marathon|runs?|running|race|races|racing|tennis|golf|cricket|football|rugby|cycling|triathlon|"
                  r"padel|fitness|yoga|swim\w*|sports?|world cup|stadium|boxing|basketball|pfl|ufc|athletes?|"
                  r"tournament|championships?|volleyball|horse|jockeys?|skydiv\w*|surf\w*|ski|skiing")),
    ("culture", _rx(r"museums?|art|arts|gallery|galleries|exhibitions?|opera|theatre|theater|concerts?|orchestra|"
                    r"heritage|history|historic|culture|cultural|library|poetry|film festival|music|musical|ballet|"
                    r"bolshoi|al fahidi|alserkal|louvre|guggenheim|book fair|literature|calligraphy|performance")),
    ("family", _rx(r"family|families|kids|children|child|toddlers?|theme parks?|water ?parks?|kidzania|legoland|"
                   r"motiongate|img worlds|playground|play area|school holidays|winter break|winter camps?|zoo|"
                   r"aquarium|dolphinarium|crocodile|santa")),
    ("outdoors", _rx(r"parks?|beach(?:es)?|desert|camping|camps?|hatta|mangroves?|gardens?|hik(?:e|es|ing)|"
                     r"trails?|kayak\w*|picnics?|outdoors?|sunsets?|nature|wildlife|safari|dunes|lakes?|mountains?|"
                     r"jebel jais|al qudra|walk|walking|walks|promenade|island|stargazing|farm|farmers")),
    ("events", _rx(r"festivals?|fireworks|drone shows?|new year|nye|christmas|festive|celebrat\w*|countdown|"
                   r"shopping festival|global village|expo city|markets?|carnival|parade|eid|national day|"
                   r"eid al etihad|events?|shows?|season", r"DSF")),
    ("tourism", _rx(r"touris(?:m|ts?)|visitors?|hotels?|resorts?|staycations?|travel\w*|passengers|cruise\w*|"
                    r"attractions?|landmarks?|burj khalifa|sightseeing|city break|visit dubai|sky views|observatory")),
    ("openings", _rx(r"opens?|opening|now open|launch\w*|unveil\w*|debut\w*|new|first|records?|guinness")),
]
THEME_OF = dict(THEME_RX)

# ---------------------------------------------------------------- title tidying

EMOJI = re.compile("[\U0001F000-\U0001FAFF\U00002600-\U000027BF\U00002B00-\U00002BFF\U00002300-\U000023FF"
                   "\U0001F1E6-\U0001F1FF\u200b-\u200f\u2060-\u206f\ufe0f\u20e3\u2066-\u2069]")
HASHTAG = re.compile(r"(?:^|\s)#[\w\u0600-\u06ff]+")
VIDEO_JUNK = re.compile(r"[\[(]\s*(?:4k|8k|hd|uhd|60 ?fps|4k/60 ?fps|official video)\s*[\])]|\b(?:4k|8k|uhd|"
                        r"60 ?fps|hdr)\b|\bultra hd\b", re.I)
PREFIX = re.compile(r"^(?:reel|watch|video|shorts?|live|photos|in pictures|exclusive|breaking|revealed)\s*[:|\-\u2013\u2014]\s*",
                    re.I)
DATE_SEG = re.compile(r"^(?:\d{1,2}(?:st|nd|rd|th)?\s+)?(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*"
                      r"\.?(?:\s+\d{1,2}(?:st|nd|rd|th)?)?,?\s*(?:20\d\d)?$|^20\d\d$|^\d{1,2}[/-]\d{1,2}[/-]\d{2,4}$",
                      re.I)
GENERIC_SEG = re.compile(r"^(?:dubai|uae|dubai,? uae|dubai vlog|uae vlog|vlog|shorts?|reels?|full video|full tour|"
                         r"full walking tour|walking tour|4k walking tour|night walk|event highlights|highlights|"
                         r"official|trailer|teaser|en|ar|eng|arabic|english|part \d+|episode \d+|ep\.? ?\d+)$", re.I)
SEP = re.compile(r"\s*[|\uff5c\u2502]\s*")
SMALL = {"a", "an", "and", "at", "by", "for", "in", "of", "on", "or", "the", "to", "with", "from", "into", "vs"}
STOP = {"the", "a", "an", "of", "to", "in", "on", "for", "and", "or", "as", "at", "by", "with", "from", "is", "are",
        "be", "its", "it", "this", "that", "new", "dubai", "uae", "has", "have", "will", "your", "you", "our", "what",
        "how", "why", "here", "s", "now", "into", "over", "after", "more", "all"}


def _ascii_share(text: str) -> float:
    letters = [c for c in text if c.isalpha()]
    return sum(c.isascii() for c in letters) / len(letters) if letters else 0.0


def _caps_share(text: str) -> float:
    letters = [c for c in text if c.isalpha() and c.isascii()]
    return sum(c.isupper() for c in letters) / len(letters) if letters else 0.0


def _shouty(text: str) -> list[str]:
    words = re.findall(r"[A-Za-z][A-Za-z']+", text)
    return [w for w in words if w.isupper() and len(w) >= 4 and w.strip("'") not in ACRONYMS]


def _recase(text: str) -> str:
    """'FESTIVE DAILY DRONE SHOW' -> 'Festive Daily Drone Show' (acronyms kept)."""
    out = []
    for i, w in enumerate(text.split()):
        core = re.sub(r"[^\w']", "", w)
        if core.upper() in ACRONYMS and core.upper() != "THE":
            out.append(w)
        elif i and core.lower() in SMALL:
            out.append(w.lower())
        else:
            out.append(w[:1].upper() + w[1:].lower())
    return " ".join(out)


def _key(name: str) -> str:
    return re.sub(r"\s+", " ", (name or "").strip().lower().removeprefix("www."))


def _brand_words(name: str) -> set[str]:
    return set(norm_title(name).split()) - {"youtube"}


def _is_brand(seg: str, brand: set[str]) -> bool:
    words = set(norm_title(seg).split()) - {"official", "channel", "tv", "com", "dubai", "uae", "the", "by", "with"}
    return not words or words <= brand


def cut(text: str, limit: int) -> str:
    """Cut an overly long title at a natural break (colon, dash, bar, semicolon, comma), else at a word."""
    if len(text) <= limit:
        return text
    lo = max(30, limit // 3)
    for rx in (r":\s", r"\s[-\u2013\u2014]\s", r";\s", r",\s", r"\s(?:as|after|with|while|amid|and)\s"):
        breaks = [m.start() for m in re.finditer(rx, text) if lo <= m.start() <= limit]
        if breaks:
            return text[:breaks[-1]].rstrip(" ,;:-\u2013\u2014")
    return text[:limit].rsplit(" ", 1)[0].rstrip(" ,;:-\u2013\u2014") + "\u2026"


def tidy(title: str, src: dict, publisher: str, names: set[str], limit: int) -> str:
    """Headline as shown: no publisher or channel tails, emoji, hashtags or video jargon; long titles cut."""
    text = clean(title)
    text = (text.replace("\u2019", "'").replace("\u2018", "'").replace("\u201c", '"').replace("\u201d", '"')
            .replace("\u00a0", " ").replace("\u2026", "..."))
    if publisher:
        text = strip_source_suffix(text, publisher)
    brand = _brand_words(src.get("publisher") or src["name"]) | _brand_words(src.get("tag") or "")
    if src["kind"] == "google":
        brand |= _brand_words(publisher)
    # ' - Publisher', ' | Site' tails (news), up to twice: 'Title | Emirates News Agency - www.wam.ae'.
    for _ in range(2):
        m = re.match(r"^(.*\S)\s+([-|\u2013\u2014])\s+([^-|\u2013\u2014]{2,45})$", text)
        if not m:
            break
        tail = _key(m.group(3))
        if tail in names or tail.removeprefix("the ") in names or _is_brand(m.group(3), brand) or \
                (m.group(2) == "|" and len(tail.split()) <= 4 and src["kind"] != "youtube"):
            text = m.group(1).strip()
        else:
            break
    text = EMOJI.sub(" ", text)
    text = HASHTAG.sub(" ", text)
    text = VIDEO_JUNK.sub(" ", text)
    text = re.sub(r"\s+", " ", text).strip()
    text = PREFIX.sub("", text)
    if src["kind"] == "youtube":
        # 'Chef Robin Hofer | Dubai Chefs' Favourites', 'Dubai Vlog | ... | Channel': keep the parts that say something.
        segs = [s.strip(" -\u2013\u2014:,.") for s in SEP.split(text)]
        segs = [s for s in segs if s and _ascii_share(s) >= 0.6 and not _is_brand(s, brand)
                and not DATE_SEG.match(s) and not GENERIC_SEG.match(s)]
        m = re.search(r"\s+(?:I|by|with)\s+([^|]{2,40})$", segs[-1]) if segs else None   # 'Coming soon. I Brand'
        if m and _is_brand(m.group(1), brand):
            segs[-1] = segs[-1][:m.start()]
        if not segs:
            return ""
        text = segs[0] if len(segs[0].split()) >= 5 or len(segs) == 1 else f"{segs[0]} \u2013 {segs[1]}"
        if src.get("recase") and _caps_share(text) > 0.7:
            text = _recase(text)
    text = re.sub(r"\s+([,.:;!?])", r"\1", text)
    text = re.sub(r"\s+", " ", text).strip(" -|:,\u2013\u2014")
    return cut(text, limit)


# ---------------------------------------------------------------- checks

def where(text: str, src: dict) -> str | None:
    """'dubai', 'uae' (the country, or another emirate) or None (not about the UAE)."""
    if _any(DUBAI_CORE, text) or any(rx.search(text) for _, rx in AREA_SURE):
        return "dubai"
    if _any(NATIONAL, text):
        return "dubai" if src.get("local") else "uae"
    if _any(OTHER_EMIRATES, text):
        return "uae"
    # Dubai-only sources: their headlines are about Dubai unless they name a place abroad
    # (a Global Village country pavilion is still Dubai).
    if src.get("local") and (not _any(ABROAD, text) or re.search(r"\bpavilions?\b", text, re.I)):
        return "dubai"
    return None


def other_emirate_only(text: str) -> bool:
    """Names another emirate and neither Dubai nor the UAE as a whole."""
    return bool(_any(OTHER_EMIRATES, text)) and not _any(DUBAI_CORE, text) \
        and not any(rx.search(text) for _, rx in AREA_SURE)


def why_not(text: str, raw: str, src: dict) -> str | None:
    """None if the headline is a feel-good Dubai story, else the reason it is not."""
    probe = re.sub(r"\bbusiness bay\b", " ", FINE_OK.sub(" ", text), flags=re.I)  # a place, not business news
    if CLICKBAIT_MARKS.search(raw) or CLICKBAIT_MARKS.search(text):
        return "clickbait: marks"
    m = _any(CLICKBAIT, text)
    if m:
        return "clickbait: %s" % m.group(0)
    if _caps_share(text) > 0.7 and len(re.sub(r"[^A-Za-z]", "", text)) >= 12:
        return "clickbait: all caps"
    shout = _shouty(text)
    if (shout and max(map(len, shout)) >= 5) or len(shout) >= 2:
        return "clickbait: shouting (%s)" % " ".join(shout[:3])
    for name, pats in (("advert", ADVERT), ("negative", NEGATIVE), ("costs/rules", COSTS_RULES),
                       ("business", BUSINESS), ("property", PROPERTY), ("gossip", GOSSIP)):
        m = _any(pats, probe)
        if m:
            return "%s: %s" % (name, m.group(0))
    m = MONEY.search(text)
    if m:
        return "costs/rules: %s" % m.group(0).strip()
    if other_emirate_only(text):
        return "another emirate, not Dubai"
    if not where(text, src):
        return "not about Dubai/UAE"
    if not _any(POSITIVE, text):
        return "no positive cue"
    return None


def _hits(pats: list[re.Pattern], text: str) -> int:
    return len({m.group(0).lower() for p in pats for m in p.finditer(text)})


def tone_of(text: str) -> int:
    """1-5: how uplifting. World firsts, records and rankings score highest, then openings and festivals.

    A world first / record / ranking is 4, or 5 with a second such cue or any other positive word.
    Otherwise two points per joy cue (opens, launches, festival, fireworks, free, award ...; two at most),
    one per softer cue (new, beach, family, dining, winter ...; two at most), minus one for service
    pieces (how to, need to know, explained): 5-6 points = 4, 3-4 = 3, 1-2 = 2, else 1.
    News about another emirate only (Abu Dhabi, Sharjah, RAK ...) is one step lower: the strand is about Dubai.
    """
    wow, joy, nice = _hits(WOW, text), _hits(JOY, text), _hits(NICE, text)
    if wow:
        tone = 5 if wow >= 2 or joy + nice >= 1 else 4
    else:
        score = 2 * min(2, joy) + min(2, nice) - bool(_any(UTILITY, text))
        tone = 4 if score >= 5 else 3 if score >= 3 else 2 if score >= 1 else 1
    if other_emirate_only(text):
        tone -= 1
    return max(1, tone)


# Specific themes win over generic ones when a headline matches several; the source's theme breaks ties.
THEME_WEIGHT = {"rankings": 1.5, "transport": 1.2, "food": 1.2, "sport": 1.2, "culture": 1.2, "family": 1.1,
                "outdoors": 1.0, "events": 1.0, "tourism": 0.9, "openings": 0.5}


def theme_of(text: str, default: str) -> str:
    best, best_score = (default if default in THEMES else "openings"), 0.0
    for name, pats in THEME_RX:
        n = _hits(pats, text)
        if not n:
            continue
        score = min(n, 3) * THEME_WEIGHT[name] + (0.15 if name == default else 0.0)
        if score > best_score:
            best, best_score = name, score
    return best


def place_of(text: str) -> str | None:
    for name, rx in AREA_RX:
        if rx.search(text):
            return name
    return None


SAME_WORD = {"biggest": "largest", "bigger": "larger", "big": "large", "sporting": "sport", "sports": "sport",
             "unveils": "launch", "unveiled": "launch", "launches": "launch", "launched": "launch", "opens": "open",
             "opening": "open", "opened": "open", "nye": "eve", "drones": "drone", "rak": "khaimah",
             "ras": "khaimah"}


def _stem(w: str) -> str:
    w = SAME_WORD.get(w, w)
    for suf in ("ing", "es", "s", "ed"):
        if len(w) > 4 + len(suf) - 1 and w.endswith(suf):
            return w[: -len(suf)]
    return w


def word_seq(text: str) -> list[str]:
    return [_stem(w) for w in re.sub(r"[^a-z0-9]+", " ", text.lower()).split() if len(w) > 2 and w not in STOP]


def tokens(text: str) -> set[str]:
    return set(word_seq(text))


def trigrams(text: str) -> set[tuple[str, ...]]:
    seq = [w for w in word_seq(text) if not w.isdigit()]
    return {tuple(seq[i:i + 3]) for i in range(len(seq) - 2)}


def is_dup(a: dict, b: dict) -> bool:
    """Same story: the same words for the most part, or a shared three-word name plus one more word."""
    if a["_norm"] == b["_norm"]:
        return True
    ta, tb = a["_tok"], b["_tok"]
    small = min(len(ta), len(tb))
    shared = len(ta & tb)
    if small >= 3 and (shared / small >= 0.7 or (small >= 5 and shared / small >= 0.6)):
        return True
    return shared >= 4 and bool(a["_tri"] & b["_tri"])


# ---------------------------------------------------------------- fetching

class Fetcher:
    def __init__(self, limits: dict, t0: float):
        self.timeout = float(limits["timeout"])
        self.end = t0 + float(limits["deadline"])
        self.google = threading.BoundedSemaphore(int(limits["google_slots"]))

    def left(self) -> float:
        return self.end - time.monotonic()

    def get(self, url: str) -> str:
        """Fetch a feed; retry a rate limit, server hiccup or timeout while the deadline allows."""
        for attempt in (1, 2, 3):
            timeout = max(3.0, min(self.timeout, self.left() - 1))
            try:
                return fetch(url, timeout=timeout, accept=ACCEPT)[2]
            except urllib.error.HTTPError as e:
                if attempt < 3 and e.code in (429, 500, 502, 503, 504) and self.left() > 2.5 * attempt + 6:
                    time.sleep(1.5 * attempt)
                    continue
                raise
            except (TimeoutError, urllib.error.URLError) as e:
                if attempt == 1 and "timed out" in str(e) and self.left() > 8:
                    continue
                raise
        raise RuntimeError("unreachable")

    def source(self, src: dict, order: int) -> tuple[list[dict], str | None, str]:
        """Return (items, error, via). Never raises."""
        via = src["kind"]
        try:
            if src["kind"] == "google":
                time.sleep(min(0.25 * order, 2.0))          # spread the searches a little
                try:
                    with self.google:
                        text = self.get(google_news(src["query"]))
                    via = "google_news"
                except urllib.error.HTTPError as e:
                    if e.code != 429 or self.left() < 8:
                        raise
                    # Google keeps refusing: the same search on Bing News (no 'when:' operator there).
                    text = self.get(bing_news(re.sub(r"\s*when:\d+[dh]\b", "", src["query"]).strip()))
                    via = "bing_news"
            elif channel := src.get("channel_id") or (re.search(r"youtube\.com/feeds/videos\.xml\?channel_id=(UC[\w-]{22})", src.get("url") or "") or [None, None])[1]:
                items, backup = youtube_channel(channel, self.timeout, self.left)
                return items, None, "youtube_api" if backup else via
            else:
                text = self.get(src["url"])
            items = parse_feed(text)
            head = text[:3000].lower()
            if not items and "<rss" not in head and "<feed" not in head:
                return [], "not a feed (%d bytes)" % len(text), via
            return items, None, via
        except urllib.error.HTTPError as e:
            return [], "HTTP %s" % e.code, via
        except Exception as e:  # noqa: BLE001 - network, TLS, timeout, parse: never stop the run
            return [], ("%s: %s" % (type(e).__name__, e))[:160], via


def real_link(link: str) -> str:
    """Bing wraps article links in a click tracker; return the article URL."""
    if "bing.com/news/apiclick" in link:
        q = urllib.parse.parse_qs(urllib.parse.urlsplit(link).query)
        if q.get("url"):
            return q["url"][0]
    return link


def publisher_name(raw: str) -> str:
    name = re.sub(r"\s+(?:on|via)\s+(?:MSN|Yahoo)\b.*$", "", (raw or "").strip(), flags=re.I)
    if name.startswith("http"):
        name = urllib.parse.urlsplit(name).netloc
    return name.removeprefix("www.") if re.fullmatch(r"www\.[\w.-]+", name) else name


def publisher_tag(name: str, publishers: dict) -> str:
    key = _key(name)
    for k in (key, key.removeprefix("the "), "www." + key):
        if k in publishers:
            return publishers[k]
    tag = re.sub(r"\.(com|net|org|ae|co\.uk|co|io|news)$", "", name.strip(), flags=re.I).upper()
    if len(tag) > 22:
        out = ""
        for w in tag.split():
            if len(out) + len(w) + 1 > 22:
                break
            out = (out + " " + w).strip()
        tag = out or tag[:22]
    return tag


# ---------------------------------------------------------------- main

def load_config() -> dict:
    cfg = load_json(CONFIG_FILE, {})
    cfg["limits"] = {**DEFAULTS, **(cfg.get("limits") or {})}
    return cfg


def collect(debug: bool = False) -> dict:
    t0 = time.monotonic()
    cfg = load_config()
    lim = cfg["limits"]
    sources = [s for s in cfg.get("sources", []) if s.get("kind") in ("youtube", "rss", "google")]
    publishers = {_key(k): v for k, v in (cfg.get("publishers") or {}).items()}
    blocked = {_key(b) for b in cfg.get("blocked_publishers") or []}
    names = set(publishers) | {_key(s.get("publisher") or s["name"]) for s in sources}
    now = now_dubai()
    oldest = now - dt.timedelta(days=float(lim["max_age_days"]))
    fetcher = Fetcher(lim, t0)

    pool = ThreadPoolExecutor(max_workers=max(1, min(int(lim["workers"]), 8, len(sources) or 1)))
    google_n = iter(range(len(sources)))
    futs = {pool.submit(fetcher.source, s, next(google_n) if s["kind"] == "google" else 0): s for s in sources}
    done, pending = wait(futs, timeout=max(1.0, fetcher.left()))
    pool.shutdown(wait=False, cancel_futures=True)

    report: dict[str, dict] = {}
    dropped: list[tuple[str, str]] = []
    cands: list[dict] = []
    for fut, src in futs.items():
        if fut in done:
            raw, error, via = fut.result()
        else:
            raw, error, via = [], "timed out (run deadline)", src["kind"]
        backup = via == "youtube_api"          # read from the official API; still a YouTube video to everything below
        via = "youtube" if backup else via
        report[src["name"]] = {"name": src["name"], "kind": src["kind"], "ok": error is None, "items": len(raw),
                               "kept": 0, "error": error, "backup": backup}
        allow = {_key(p) for p in src.get("publishers") or []}
        for pos, rec in enumerate(raw):
            label = src["name"]
            if src["kind"] == "google":
                publisher = publisher_name(rec.get("source") or "")
                label = "%s via %s" % (publisher or "?", src["name"])
            else:
                publisher = src.get("publisher") or src["name"]
            text = tidy(rec.get("title") or "", src, publisher, names, int(lim["max_len"]))
            date = rec.get("date")

            def drop(reason: str) -> None:
                if debug:
                    dropped.append((text or clean(rec.get("title") or ""), "%s [%s]" % (reason, label)))

            if src["kind"] == "google":
                if not publisher or _key(publisher) in blocked or re.match(r"(?:city|town|county|state) of ", _key(publisher)):
                    drop("blocked publisher")
                    continue
                if _ascii_share(publisher) < 0.6:
                    drop("non-English publisher")
                    continue
                if allow and _key(publisher) not in allow:
                    drop("not from %s" % "/".join(src.get("publishers")))
                    continue
            if date is None:
                drop("no date")
                continue
            date = min(date.astimezone(now.tzinfo), now)
            if date < oldest:
                drop("old (%d days)" % (now - date).days)
                continue
            if not text or _ascii_share(text) < 0.8:
                drop("not English")
                continue
            if len(text) < int(lim["min_len"]) or len(text.split()) < 3:
                drop("too short")
                continue
            why = why_not(text, rec.get("title") or "", src)
            if why:
                drop(why)
                continue
            link = real_link(rec.get("link") or "")
            source = publisher or src["name"]
            prio = float(src.get("priority", 3))
            if src["kind"] == "google":
                tag = publisher_tag(publisher, publishers)
                item_via = "%s:%s" % (via, publisher)
                if not any(k in publishers for k in (_key(publisher), _key(publisher).removeprefix("the "))):
                    prio += 0.5          # the same story from a known outlet wins
            else:
                tag = src.get("tag") or publisher_tag(source, publishers)
                item_via = src["kind"]
            cands.append({
                "tag": tag, "text": text, "source": source,
                "url": link if link.startswith("https://") else None,
                "date": date, "topic": "life", "theme": theme_of(text, src.get("theme", "openings")),
                "via": item_via, "tone": tone_of(text), "place": place_of(text),
                "summary": rec.get("summary") or "", "_src": src["name"], "_kind": src["kind"], "_prio": prio, "_pos": pos,
                "_norm": norm_title(text), "_tok": tokens(text), "_tri": trigrams(text),
            })

    # Near-duplicates across sources: keep the most uplifting telling, then the preferred source, then the newest.
    cands.sort(key=lambda c: (-c["tone"], c["_prio"], -c["date"].timestamp(), c["_pos"]))
    unique: list[dict] = []
    for c in cands:
        twin = next((u for u in unique if is_dup(u, c)), None)
        if twin is not None:
            if debug:
                dropped.append((c["text"], "duplicate of: %s [%s]" % (twin["text"], c["_src"])))
            continue
        unique.append(c)

    # Most uplifting first, newest first within a tone; caps per feed, per publisher and per theme.
    # News searches find the most "world's first" headlines, so they get at most max_google places, and
    # the channels the office follows (YouTube) get at least min_youtube places when they have something.
    total, per_source, per_theme_cap = int(lim["total"]), int(lim["per_source"]), int(lim["per_theme"])
    caps = {s["name"]: min(int(s.get("cap", per_source)), per_source) for s in sources}
    count: dict[tuple[str, str], int] = {}
    chosen: list[dict] = []

    def blocked_by(c: dict) -> str | None:
        if count.get(("src", c["_src"]), 0) >= caps.get(c["_src"], per_source):
            return "source cap"
        if count.get(("pub", _key(c["source"])), 0) >= per_source:
            return "publisher cap"
        if count.get(("theme", c["theme"]), 0) >= per_theme_cap:
            return "theme cap (%s)" % c["theme"]
        if c["_kind"] == "google" and count.get(("kind", "google"), 0) >= int(lim["max_google"]):
            return "news-search share"
        if len(chosen) >= total:
            return "over total"
        return None

    def take(c: dict) -> None:
        for k in (("src", c["_src"]), ("pub", _key(c["source"])), ("theme", c["theme"]), ("kind", c["_kind"])):
            count[k] = count.get(k, 0) + 1
        chosen.append(c)

    ranked = sorted(unique, key=lambda c: (-c["tone"], -c["date"].timestamp()))
    for c in [c for c in ranked if c["_kind"] == "youtube" and c["tone"] >= 2]:
        if count.get(("kind", "youtube"), 0) >= int(lim["min_youtube"]):
            break
        if not blocked_by(c):
            take(c)
    for c in ranked:
        if c in chosen:
            continue
        reason = blocked_by(c)
        if reason:
            if debug:
                dropped.append((c["text"], "%s [%s]" % (reason, c["_src"])))
            continue
        take(c)
    chosen.sort(key=lambda c: (-c["tone"], -c["date"].timestamp()))

    for c in chosen:
        report[c["_src"]]["kept"] += 1
    out = {
        "items": [{"tag": c["tag"], "text": c["text"], "source": c["source"], "url": c["url"],
                   "date": iso(c["date"]), "topic": c["topic"], "theme": c["theme"], "via": c["via"], "summary": c["summary"],
                   "tone": c["tone"], "place": c["place"]} for c in chosen],
        "sources": list(report.values()),
        "generated_at": iso(now),
        "seconds": round(time.monotonic() - t0, 1),
    }
    if debug:
        out["dropped"] = dropped
    return out


if __name__ == "__main__":
    import json

    sys.stdout.reconfigure(encoding="utf-8")
    print(json.dumps(collect(debug="--debug" in sys.argv), ensure_ascii=False, indent=1))
