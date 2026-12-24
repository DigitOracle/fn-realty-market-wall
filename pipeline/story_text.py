"""The text and figures under a TOP STORY headline come from the story itself.

    apply(stories, known)   gives each news story its own summary, and figures found in it

The summary is the publisher's own: the description in its feed (or under its YouTube video), else the one Bing News
carries for the same headline. No AI writes anything here, and nothing is guessed: a story with no summary keeps the
text we make from our own data only when that data is what the story is about (a property, rates or share-price
story). Any other story without a summary is left to the LATEST ticker.
Oil news shows only the prices the story states: outlets and our price feed often quote different contracts, a few
dollars apart, so our figure under their headline reads as a mistake.
"""
from __future__ import annotations

import re
import time
from concurrent.futures import ThreadPoolExecutor

from common import bing_news, fetch, parse_feed

LIMIT = 210                     # characters: four lines beside the picture
SAME = 0.6                      # how alike two headlines must be to count as the same story
_STOP = {"the", "and", "for", "with", "from", "its", "this", "that"}


def _words(s: str) -> set:
    return {w for w in re.findall(r"[a-z0-9]+", (s or "").lower()) if len(w) > 2 and w not in _STOP}


def alike(a: str, b: str) -> float:
    x, y = _words(a), _words(b)
    return len(x & y) / max(1, len(x | y))


def tidy(text: str, headline: str, source: str = "") -> str:
    """One or two clean sentences, or '' when the summary only repeats the headline."""
    t = re.sub("[\u200b-\u200f\u00ad\ufeff]", "", text or "")
    t = re.split(r"#\w|https?://|www\.", t)[0]
    t = re.sub("[\U0001F000-\U0001FAFF\u2600-\u27BF\uFE0F\u200D]", " ", t)
    t = re.sub(r"([a-z0-9)])([.!?])([A-Z])", r"\1\2 \3", t)
    t = re.sub(r"\s+", " ", t).strip(" -–|·")
    if t.lower().startswith(headline.lower()):
        t = t[len(headline):].strip(" -–|·.:")
    if len(t) < 40 or len(_words(t) - _words(headline) - _words(source)) < 5:
        return ""
    cut_off = bool(re.search(r"(\.\.\.|…)$", t))
    mid_word = bool(re.search(r"\S(\.\.\.|…)$", t))
    t = re.sub(r"\s*(\.\.\.|…)$", "", t).strip()
    if cut_off or len(t) > LIMIT:
        ends = [m.end() for m in re.finditer(r"(?<![A-Z])(?<!\bMr)(?<!\bDr)[.!?](?=\s|$)", t[:LIMIT])]
        if ends and ends[-1] >= 60:
            return t[:ends[-1]].strip()
        t = t[:LIMIT].rsplit(" ", 1)[0] if mid_word or len(t) > LIMIT else t
        return t.rstrip(" ,;:-–") + "…"
    if t[-1] == ":":                # it was leading into a list
        t = t[:max(t.rfind(". ") + 1, 0)] or t.rstrip(" :")
    return t if t[-1] in ".!?" else t + "."


def look_up(headline: str, source: str) -> str:
    """Bing News' summary of the same story, the same outlet's first."""
    try:
        items = parse_feed(fetch(bing_news(headline), timeout=10)[2])
    except Exception:
        return ""
    near = [(alike(source, i["source"]) > 0, alike(headline, i["title"]), i["summary"]) for i in items]
    for _, _, summary in sorted((n for n in near if n[1] >= SAME), key=lambda n: n[:2], reverse=True):
        t = tidy(summary, headline, source)
        if t:
            return t
    return ""


# ---------------------------------------------------------------- figures named in the story

_NOUNS = (r"homes|houses|units|villas|townhouses|apartments|residences|rooms|keys|suites|hotels|restaurants|cafes|brands|stores|"
          r"shops|floors|storeys|towers|buildings|plots|parks|beaches|trees|jobs|employees|staff|crew|visitors|guests|tourists|"
          r"passengers|residents|students|schools|families|flights|destinations|routes|stations|buses|taxis|vehicles|drones|shows|"
          r"performances|concerts|events|artists|teams|runners|athletes|countries|nationalities|exhibitors|companies|investors|"
          r"days|nights|weeks|months|years|hours|minutes|km|kilometres|sq ?ft|sq ?m|hectares|acres|tonnes")
_BEFORE = r"new|luxury|residential|public|cabin|play|community|branded|waterfront|international|hotel|free|smart|electric"
_COUNT = re.compile(rf"(?<![\w.,$])(\d[\d,]*(?:\.\d+)?)[\s-]?(million|billion|mln|bln|mn|bn|m)?\s+((?:(?:{_BEFORE})\s+)?(?:{_NOUNS}))\b", re.I)
_MONEY = re.compile(r"(AED|Dhs?|US ?\$|USD|\$)\s?(\d[\d,]*(?:\.\d+)?)\s?(trillion|billion|million|trn|bln|mln|bn|mn|m)?\b"
                    r"(?:\s+(?:in|worth of|of)\s+(sales|deals|contracts|investments?|funding|revenue|profits?|projects|homes))?", re.I)
_UNIT = {"trillion": "tn", "trn": "tn", "billion": "bn", "bln": "bn", "bn": "bn", "million": "M", "mln": "M", "mn": "M", "m": "M"}


def facts(text: str) -> list[dict]:
    """Up to three figures the story states, each with the words it states them in."""
    found = []
    for m in _MONEY.finditer(text):
        dirhams = m[1].lower() in ("aed", "dh", "dhs")
        if m[3] or len(re.sub(r"\D", "", m[2])) >= 4:
            if not dirhams and re.search(r"\bAED ?\d", text):     # the same amount in both currencies: keep dirhams
                continue
            value, what = m[2] + _UNIT.get((m[3] or "").lower(), ""), (m[4] or "").lower()
            found.append((m.start(), value if dirhams else "$" + value,
                          (f"AED in {what}" if what else "AED") if dirhams else (f"In {what}" if what else "US dollars")))
    for m in _COUNT.finditer(text):
        label = re.sub(r"(?i)^sq ?(ft|m)$", lambda u: f"Sq {u[1].lower()}", m[3])
        found.append((m.start(), m[1] + _UNIT.get((m[2] or "").lower(), ""), label[0].upper() + label[1:].lower()))
    out = []
    for _, value, label in sorted(found):
        if len(value) <= 8 and not any(o["value"] == value or o["label"] == label for o in out):
            out.append({"value": value, "label": label})
    return out[:3]


_OIL = re.compile(r"(?:US ?)?\$ ?(\d{2,3}(?:\.\d+)?)(?![\d,.]*\d)(?!\s?(?:trillion|billion|million|trn|bln|mln|bn|mn|tn|m)\b)", re.I)
_MOVE = re.compile(r"\b(?:(rise[sn]?|rose|up|gain(?:s|ed)?|climb(?:s|ed)?|jump(?:s|ed)?|surge[sd]?|higher|add(?:s|ed)?|rall(?:y|ies|ied))|"
                   r"(fall(?:s|en)?|fell|down|drop(?:s|ped)?|slip(?:s|ped)?|slide[sd]?|slid|lose[sd]?|lost|lower|tumble[sd]?|plunge[sd]?|decline[sd]?|dip(?:s|ped)?))"
                   r"\b(?:\s+(?:by|as much as|about|around|nearly|almost|over|some|a further))*(?:\s+\$?[\d.]+(?: cents?)?,? or)?\s+(more than\s+)?(\d+(?:\.\d+)?)\s?(?:%|per ?cent\b)", re.I)


def oil_facts(text: str) -> list[dict]:
    """The oil prices and the price move a story states: '$93' under Brent crude, '3%+' under Rise in oil price."""
    out = []
    def add(value, label):
        if not any(o["value"] == value or o["label"] == label for o in out):
            out.append({"value": value, "label": label})
    for m in _OIL.finditer(text):
        # the name nearest before the price in its sentence, else the first one after it
        before = re.split(r"[.!?]\s", text[:m.start()])[-1]
        names = re.findall(r"\b(brent|wti|west texas|murban|dubai crude)\b", before, re.I) or \
            re.findall(r"^[^.!?]*?\b(brent|wti|west texas|murban|dubai crude)\b", text[m.end():], re.I)
        name = (names[-1] if names else "").lower()
        add("$" + m[1], {"brent": "Brent crude", "wti": "WTI crude", "west texas": "WTI crude", "murban": "Murban crude",
                         "dubai crude": "Dubai crude"}.get(name, "Oil, a barrel"))
    for m in _MOVE.finditer(text):
        before = re.split(r"[.!?]\s", text[:m.start()])[-1]
        what = re.findall(r"\b(brent|wti|west texas|oil|crude)\b", before, re.I)       # whose move it is; none named, not used
        if what:
            what = {"brent": "Brent", "wti": "WTI", "west texas": "WTI"}.get(what[-1].lower(), "oil price")
            if what == "oil price" and re.search(r"\bbrent\b[^,;]*$", before, re.I):   # "Brent crude rose"
                what = "Brent"
            add(m[4] + "%" + ("+" if m[3] else ""), ("Rise in " if m[1] else "Fall in ") + what)
    return out[:3]


# ---------------------------------------------------------------- put it on the stories


_SUB = {"property": "PROPERTY NEWS", "projects": "PROJECT NEWS", "launch": "NEW LAUNCH", "developer": "DEVELOPER NEWS",
        "economy": "BUSINESS NEWS", "travel": "TRAVEL NEWS", "shipping": "SHIPPING NEWS"}


def apply(stories: list[dict], known: dict, blocked: re.Pattern | None = None) -> list[dict]:
    """`known` is last time's stories by id, so each story is looked up once. Returns the stories fit for the panel."""
    def text_for(s: dict) -> str:
        text = (known.get(s["id"]) or {}).get("summary") or tidy(s.get("summary") or "", s["headline"], s.get("source") or "")
        if text or "youtube.com" in (s.get("url") or ""):
            return text
        return look_up(s["headline"], s.get("source") or "")

    t0, news = time.time(), [s for s in stories if s["kind"] == "news"]
    with ThreadPoolExecutor(4) as pool:
        texts = dict(zip([s["id"] for s in news], pool.map(text_for, news)))
    keep = []
    for s in stories:
        if s["kind"] != "news":
            keep.append(s)
            continue
        text, about = texts[s["id"]], s.pop("about", None)     # about: what our own figures say about the story's subject
        if text and blocked and blocked.search(text):
            text = ""
        s["summary"] = text
        if not text and about in (None, "oil"):
            continue
        if text:
            s["dek"] = text
            if about == "oil":
                s["figs"], s["place_sub"] = oil_facts(f"{s['headline']}. {text}"), "OIL NEWS"
            named = facts(f"{s['headline']}. {text}")
            if s.get("group") == "energy":         # the name over the picture: what the story is about
                s["place_title"] = ("Fuel prices" if re.search(r"\b(fuel|petrol|diesel)\b", s["headline"], re.I) else
                                    "Gulf shipping" if s["topic"] == "shipping" else
                                    "Brent crude" if re.search(r"\bbrent\b", f"{s['headline']} {text}", re.I) else "Oil prices")
            if about is None or (about == "property" and named):
                s["figs"] = named
                s["place_sub"] = s["place_sub"].split(" · ")[0] if s["topic"] == "life" else _SUB.get(s["topic"], "NEWS")
        s["own_text"] = True
        keep.append(s)
    print(f"  story text: {sum(1 for t in texts.values() if t)} of {len(news)} news stories have their own summary, "
          f"{len(stories) - len(keep)} left out, {time.time() - t0:.1f}s", flush=True)
    return keep
