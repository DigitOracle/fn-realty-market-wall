"""TOP STORY rotation: a new story every hour, mixing DLD stories with news that links to our own figures.

    week_stats(con, week)   area, developer and citywide figures for the comparison week (runs in the property job)
    news_candidates(...)    headlines from the feeds that link to figures we hold; the rest stay in the ticker
    build_top(...)          merge with the DLD stories (pipeline/dld_stories.py), rank, and lay out an hourly schedule

The schedule covers today and tomorrow, so the page changes story on the hour without new data.
Hours already shown are kept between runs (pipeline/state/top_schedule.json), so a refresh never
repeats a story the same day or swaps the one on screen.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import re

import story_text
from common import ROOT, STATE, iso, load_json, save_json

DUBAI = dt.timezone(dt.timedelta(hours=4))
MONTHS = "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split()
DAYS = "Monday Tuesday Wednesday Thursday Friday Saturday Sunday".split()
STATEFILE = STATE / "top_schedule.json"

OFFICE = range(9, 21)          # hours that rotate; 07:00-09:00 is the morning lead, 21:00-07:00 the lead again
NEWS_MAX_HOURS = 48            # a headline older than this is ticker material, not a top story
LAUNCH_MAX_HOURS = 24 * 7
MIN_SCORE = {"dld": 35, "news": 50, "life": 45}

# ----------------------------------------------------------------------------- figures for the comparison week


def week_stats(con, week: dict) -> dict:
    """Sales by area (popular name), developer and citywide, for the comparison week and its base week."""
    import dld
    rng = [dt.date.fromisoformat(str(week[k])) for k in ("start", "end", "base_start", "base_end")]
    raw = [r[0] for r in con.execute("SELECT DISTINCT area FROM tx WHERE area IS NOT NULL").fetchall()]
    con.execute("CREATE OR REPLACE TEMP TABLE area_map (area VARCHAR, pop VARCHAR)")
    con.executemany("INSERT INTO area_map VALUES (?, ?)", [(a, dld.area_name(a)) for a in raw])
    span = "(d BETWEEN $1 AND $2 OR d BETWEEN $3 AND $4)"

    areas: dict[str, dict] = {}
    for pop, cur, n, off, aed, ppsm in con.execute(f"""
        SELECT m.pop, d >= $1, count(*), count(*) FILTER (WHERE reg='Off-Plan'), sum(v),
               median(v / sqm) FILTER (WHERE sub IN ('Flat','Villa') AND sqm > 10)
        FROM tx JOIN area_map m USING (area) WHERE grp='Sales' AND {span} GROUP BY 1, 2""", rng).fetchall():
        a = areas.setdefault(pop, {"deals": 0, "deals_base": 0, "offplan": 0, "aed": 0.0, "ppsf": None})
        if cur:
            a.update(deals=n, offplan=off, aed=float(aed or 0), ppsf=round(ppsm / dld.SQFT) if ppsm else None)
        else:
            a["deals_base"] = n

    brands: dict[str, dict] = {}
    for brand, cur, n, aed in con.execute(f"""
        SELECT p.brand, d >= $1, count(*), sum(v) FROM tx t JOIN proj p ON p.pkey = upper(trim(t.project))
        WHERE grp='Sales' AND {span} GROUP BY 1, 2""", rng).fetchall():
        b = brands.setdefault(dld.brand_name(brand), {"deals": 0, "aed": 0.0, "deals_base": 0, "aed_base": 0.0})
        if cur:
            b["deals"] += n
            b["aed"] += float(aed or 0)
        else:
            b["deals_base"] += n
            b["aed_base"] += float(aed or 0)

    city = {}
    segs = {"villa": "sub = 'Villa'", "flat": "sub = 'Flat'", "ready": "reg = 'Ready' AND sub IN ('Flat','Villa')",
            "offplan": "reg = 'Off-Plan' AND sub IN ('Flat','Villa')"}
    seg_sql = ", ".join(f"count(*) FILTER (WHERE grp='Sales' AND {w}), "
                        f"median(v / sqm) FILTER (WHERE grp='Sales' AND {w} AND sqm > 10)" for w in segs.values())
    for row in con.execute(f"""
        SELECT d >= $1, count(*) FILTER (WHERE grp='Sales'), count(*) FILTER (WHERE grp='Sales' AND reg='Off-Plan'),
               sum(v) FILTER (WHERE grp='Sales'),
               median(v / sqm) FILTER (WHERE grp='Sales' AND sub IN ('Flat','Villa') AND sqm > 10),
               count(*) FILTER (WHERE grp='Mortgage'), {seg_sql}
        FROM tx WHERE {span} GROUP BY 1""", rng).fetchall():
        cur, n, off, aed, ppsm, mort = row[:6]
        seg = {k: {"deals": row[6 + 2 * i], "ppsf": round(row[7 + 2 * i] / dld.SQFT) if row[7 + 2 * i] else None}
               for i, k in enumerate(segs)}
        city["cur" if cur else "base"] = {"deals": n, "offplan": off, "aed": float(aed or 0),
                                          "ppsf": round(ppsm / dld.SQFT) if ppsm else None, "mortgages": mort,
                                          "segments": seg}
    try:                             # Ejari leases (TEMP table `rent`, made by dld.rent_lines): people moving in
        for cur, new, total in con.execute(f"""
            SELECT d >= $1, count(*) FILTER (WHERE version = 'New'), count(*) FROM rent WHERE {span} GROUP BY 1""",
                                           rng).fetchall():
            city.setdefault("cur" if cur else "base", {}).update(new_leases=new, leases=total)
    except Exception:
        pass
    return {"areas": areas, "brands": brands, "city": city}


# ----------------------------------------------------------------------------- formatting


def pct(a, b):
    return None if not b else round(100.0 * (a - b) / b, 1)


def signed(p, unit="%"):
    if p is None:
        return "n/a"
    if unit == "bp":
        return f"{'+' if p >= 0 else '−'}{abs(round(p))} bp"
    return f"{'+' if p >= 0 else '−'}{abs(p):.1f}%"


def moved(p, unit="%"):
    """'up 3.8%' / 'down 11.3%' / 'unchanged'."""
    if p is None or abs(p) < 0.05:
        return "unchanged"
    amount = f"{abs(round(p))} bp" if unit == "bp" else f"{abs(p):.1f}%"
    return f"{'up' if p > 0 else 'down'} {amount}"


def short_money(v: float) -> str:
    """For a figure box: '1.35bn', '34.8M'."""
    if v >= 1e9:
        return f"{v / 1e9:.2f}bn"
    if v >= 1e8:
        return f"{v / 1e6:.0f}M"
    return f"{v / 1e6:.1f}M"


def day_label(d: dt.date) -> str:
    return f"{d.day} {MONTHS[d.month - 1]}"


def parse_time(s) -> dt.datetime | None:
    try:
        t = dt.datetime.fromisoformat(str(s))
        return t if t.tzinfo else t.replace(tzinfo=DUBAI)
    except (TypeError, ValueError):
        return None


def sid(prefix: str, text: str) -> str:
    return f"{prefix}-{hashlib.sha1(text.encode('utf-8')).hexdigest()[:10]}"


# ----------------------------------------------------------------------------- which headlines can be a top story

AUTHORITY = {"reuters", "bloomberg", "the national", "khaleej times", "gulf news", "arabian business", "meed",
             "zawya", "gulf business", "agbi", "wam", "financial times", "cnbc", "time out dubai"}
BLOCK = re.compile(r"\b(killed|kills?|dead|deaths?|dies|casualt\w*|hostages?|gaza|displaced|genocide|terror\w*|"
                   r"bomb\w*|missiles?|drones?|shooting|arrest\w*|jailed|sentenced|fraud|scam\w*|lawsuit|sues|"
                   r"murder\w*|war)\b", re.I)
UAE = re.compile(r"\b(uae|dubai|abu dhabi|emirat\w*|sharjah|ras al khaimah|ajman|dxb|dfm|adx|gcc|gulf|hormuz)\b", re.I)
NOT_UAE_STORY = re.compile(r"\b(i-t dept|income tax department|hmrc|irs)\b", re.I)
LANDMARKS = {"dubai islands": "Palm Deira", "dubai creek harbour": "Creek Harbour",
             "creek harbour": "Creek Harbour", "expo city": "Dubai South", "jumeirah village circle": "JVC",
             "jumeirah village triangle": "JVT", "jumeirah lake towers": "JLT", "sobha heartland": "Sobha Hartland",
             "dubai hills estate": "Dubai Hills", "downtown dubai": "Downtown Dubai", "damac hills": "DAMAC Hills"}
NOT_PLACES = {"Horizon", "Business Park", "Island 2", "Palmarosa", "Dubai", "Liwan", "Bukadra", "Jebel Ali"}
LISTED = {"Emaar": "EMAAR", "Emaar Properties": "EMAAR", "Emaar Development": "EMAAR DEV", "Deyaar": "DEYAAR",
          "Union Properties": "UNION PROPERTIES"}


def place_index(stats: dict) -> list[tuple[re.Pattern, str]]:
    names = {}
    for pop, a in stats.get("areas", {}).items():
        if pop in NOT_PLACES or a.get("deals", 0) < 10 or len(pop) < 3:
            continue
        if len(pop) <= 4 and not pop.isupper():
            continue
        names[pop.lower()] = pop
    for alias, pop in LANDMARKS.items():
        if stats.get("areas", {}).get(pop, {}).get("deals", 0) >= 5:
            names[alias] = pop
    ordered = sorted(names.items(), key=lambda kv: -len(kv[0]))       # longest name wins
    return [(re.compile(r"(?<![\w-])" + re.escape(k) + r"(?![\w-])", re.I), v) for k, v in ordered]


def find_place(text: str, places) -> str | None:
    for rx, pop in places:
        if rx.search(text):
            return pop
    return None


def route(text: str, topic: str) -> str | None:
    t = text.lower()
    if re.search(r"al maktoum (international|airport)|\bdwc\b|dubai world central", t):
        return "dwc"
    if re.match(r"\s*(gold|silver|bitcoin|crypto)\b", t):
        return None
    if re.search(r"\b((gulf|gcc) (stocks|shares|markets)|(uae|dubai|abu dhabi) (stocks|equities))\b", t):
        return "adx" if "abu dhabi" in t else "markets"
    if topic == "oil" or re.search(r"\b(brent|crude|oil prices?|opec)\b", t):
        return "fuel" if re.search(r"\b(petrol|fuel|diesel)\b", t) else "oil"
    if topic == "shipping" or re.search(r"\b(hormuz|tankers?|shipping|red sea)\b", t):
        return "shipping"
    if topic == "rates" or re.search(r"\b(interest rates?|rate (cut|hike)s?|the fed|fed (rate|hike|cut)s?|mortgages?|eibor)\b", t):
        return "rates"
    if re.search(r"\b(stocks?|shares|bourse|ipo|listings?|index)\b|\b(dfm|adx)\b", t) and \
            re.search(r"\b(propert\w*|real estate|developers?|emaar|aldar|damac|deyaar|uae stocks|dubai stocks|dfm index|stock market)\b", t):
        return "adx" if re.search(r"abu dhabi|\badx\b|aldar", t) else "markets"
    if topic in ("property", "projects") and re.search(r"\bdubai\b", t):
        return "city"
    return None


# ----------------------------------------------------------------------------- hooks: a headline plus our figures


class Ctx:
    def __init__(self, stats: dict, markets: list, week: dict):
        self.stats = stats
        self.mk = {m["label"]: m for m in markets if m.get("kind") == "market"}
        self.end = dt.date.fromisoformat(str(week["end"]))
        self.base_start = dt.date.fromisoformat(str(week["base_start"]))
        consecutive = week.get("label") == "WEEK ON WEEK"
        self.wk = f"in the week to {day_label(self.end)}"
        self.vs = "on the week before" if consecutive else f"on the week of {day_label(self.base_start)}"
        self.wk_short = f"wk to {day_label(self.end)}"
        self.vs_short = "vs week before" if consecutive else f"vs week of {day_label(self.base_start)}"

    def market(self, label):
        m = self.mk.get(label)
        return m if m and m.get("change") is not None else None


def hook_area(c: Ctx, area: str) -> dict | None:
    a = c.stats["areas"].get(area)
    if not a or a["deals"] < 10:
        return None
    share = round(100 * a["offplan"] / a["deals"]) if a["deals"] else 0
    ch = pct(a["deals"], a["deals_base"]) if a["deals_base"] >= 10 else None
    figs = [{"value": f"{a['deals']:,}", "label": f"Sales"}, {"value": f"{share}%", "label": "Bought off-plan"}]
    figs.append({"value": signed(ch), "label": c.vs_short} if ch is not None and abs(ch) < 400 else
                {"value": f"{a['ppsf']:,}" if a.get("ppsf") else short_money(a["aed"]),
                 "label": "AED per sq ft" if a.get("ppsf") else "AED of sales"})
    dek = f"{area} recorded {a['deals']:,} property sales {c.wk}, {share}% of them off-plan"
    dek += f", {moved(ch)} {c.vs}." if ch is not None and abs(ch) < 400 else "."
    if a.get("ppsf"):
        dek += f" Homes there sold for a typical AED {a['ppsf']:,} per sq ft."
    return {"figs": figs, "dek": dek, "place_title": area, "area": area,
            "place_sub": f"{a['deals']:,} SALES · {share}% OFF-PLAN", "icon": "d-map-pin", "strength": abs(ch or 0)}


def hook_energy(c: Ctx, photo: str) -> dict | None:
    brent, dfm, emaar = c.market("BRENT"), c.market("DFM INDEX"), c.market("EMAAR")
    if not brent or not (dfm or emaar):
        return None
    day = brent.get("day_change")
    figs = [{"value": brent["value"], "label": "Brent crude"}]
    if day is not None:
        figs.append({"value": signed(day), "label": "Latest session"})
    figs.append({"value": signed(brent["change"]), "label": "Past week"})
    dek = (f"Brent crude is at {brent['value']}, " + (f"{moved(day)} in the latest session and " if day is not None else "")
           + f"{moved(brent['change'])} over the past week.")
    parts = [f"the DFM index is {moved(m.get('day_change'))} on the day" if (m := dfm) and m.get("day_change") is not None else None,
             f"Emaar shares are {moved(m.get('day_change'))}" if (m := emaar) and m.get("day_change") is not None else None]
    if any(parts):
        dek += " In Dubai, " + " and ".join(p for p in parts if p) + "."
    if len(figs) < 3 and (dfm or emaar):
        second = dfm or emaar
        figs.append({"value": signed(second["change"]), "label": f"{'DFM index' if dfm else 'Emaar shares'}, week"})
    return {"figs": figs, "dek": dek, "place_title": "Brent crude", "photo_topic": photo, "icon": "d-drop",
            "place_sub": f"{brent['value']} · {signed(brent['change'])} THIS WEEK", "strength": abs(brent["change"])}


def hook_rates(c: Ctx) -> dict | None:
    cur, base = c.stats["city"].get("cur"), c.stats["city"].get("base")
    ust = c.market("US 10-YEAR")
    if not cur or not base or not cur.get("mortgages"):
        return None
    ch = pct(cur["mortgages"], base["mortgages"])
    figs = [{"value": f"{cur['mortgages']:,}", "label": f"Mortgages"},
            {"value": signed(ch), "label": c.vs_short}]
    dek = f"Dubai buyers registered {cur['mortgages']:,} mortgages {c.wk}, {moved(ch)} {c.vs}."
    if ust:
        figs.append({"value": ust["value"], "label": "US 10-year yield"})
        dek += f" The US 10-year Treasury yield is {ust['value']}, {moved(ust['change'], ust.get('unit', '%'))} over the past week."
    if len(figs) < 3:
        figs.append({"value": f"{round(100 * cur['offplan'] / cur['deals'])}%", "label": "Sales bought off-plan"})
    return {"figs": figs, "dek": dek, "place_title": "Mortgages", "photo_topic": "rates", "icon": "d-bank",
            "place_sub": f"{cur['mortgages']:,} · {signed(ch)} ON THE WEEK", "strength": abs(ch or 0)}


def hook_markets(c: Ctx, abu_dhabi: bool) -> dict | None:
    idx = c.market("ADX INDEX" if abu_dhabi else "DFM INDEX")
    other = c.market("DFM INDEX" if abu_dhabi else "ADX INDEX")
    emaar = c.market("EMAAR")
    if not idx:
        return None
    name = "ADX index" if abu_dhabi else "DFM index"
    day = idx.get("day_change")
    figs = [{"value": idx["value"], "label": name}]
    if day is not None:
        figs.append({"value": signed(day), "label": "Latest session"})
    figs.append({"value": signed(idx["change"]), "label": "Past week"})
    dek = (f"The {name} stands at {idx['value']}, " + (f"{moved(day)} in the latest session and " if day is not None else "")
           + f"{moved(idx['change'])} over the past week.")
    if emaar:
        dek += f" Emaar shares are {moved(emaar['change'])} over the week."
    elif other:
        dek += f" The {'DFM' if abu_dhabi else 'ADX'} index is {moved(other['change'])} over the week."
    return {"figs": figs, "dek": dek, "place_title": name.replace(" index", " Index"),
            "photo_topic": "abudhabi" if abu_dhabi else "markets", "icon": "d-chart-line-up",
            "place_sub": f"{idx['value']} · {signed(idx['change'])} THIS WEEK", "strength": abs(idx["change"])}


SEGMENT_WORDS = [("villa", r"\b(villas?|townhouses?)\b", "villa"), ("flat", r"\b(apartments?|flats?)\b", "apartment"),
                 ("ready", r"\b(resale|secondary|ready)\b", "ready-home"), ("offplan", r"\boff[- ]plan\b", "off-plan home")]


def hook_city(c: Ctx, text: str = "") -> dict | None:
    cur, base = c.stats["city"].get("cur"), c.stats["city"].get("base")
    if not cur or not base:
        return None
    for key, rx, word in SEGMENT_WORDS:
        if re.search(rx, text, re.I) and cur.get("segments", {}).get(key, {}).get("deals"):
            sc, sb = cur["segments"][key], base["segments"][key]
            ch = pct(sc["deals"], sb["deals"])
            figs = [{"value": f"{sc['deals']:,}", "label": f"{word.capitalize()} sales"},
                    {"value": signed(ch), "label": c.vs_short}]
            if sc.get("ppsf"):
                figs.append({"value": f"{sc['ppsf']:,}", "label": "AED per sq ft"})
            dek = f"Dubai recorded {sc['deals']:,} {word} sales {c.wk}, {moved(ch)} {c.vs}"
            dek += f", at a typical AED {sc['ppsf']:,} per sq ft." if sc.get("ppsf") else "."
            dek += f" Across all homes, {cur['deals']:,} sales were registered."
            return {"figs": figs, "dek": dek, "place_title": "Dubai", "photo_topic": "skyline", "icon": "d-buildings",
                    "place_sub": f"{sc['deals']:,} {word.upper()} SALES · {signed(ch)}", "strength": abs(ch or 0)}
    ch = pct(cur["aed"], base["aed"])
    share = round(100 * cur["offplan"] / cur["deals"])
    figs = [{"value": short_money(cur["aed"]), "label": "AED sold in Dubai"},
            {"value": f"{cur['deals']:,}", "label": "Sales in Dubai"},
            {"value": f"{cur['ppsf']:,}" if cur.get("ppsf") else f"{share}%",
             "label": "AED per sq ft" if cur.get("ppsf") else "Bought off-plan"}]
    dek = (f"Dubai recorded {cur['deals']:,} property sales worth AED {short_money(cur['aed'])} {c.wk}, "
           f"value {moved(ch)} {c.vs}. {share}% were bought off-plan.")
    return {"figs": figs, "dek": dek, "place_title": "Dubai", "photo_topic": "skyline", "icon": "d-buildings",
            "place_sub": f"{cur['deals']:,} SALES · {share}% OFF-PLAN", "strength": abs(ch or 0)}


def match_brand(c: Ctx, name: str) -> tuple[str, dict] | None:
    n = (name or "").lower().strip()
    if not n:
        return None
    best = None
    for brand, b in c.stats.get("brands", {}).items():
        bl = brand.lower()
        if bl == n or bl.startswith(n + " ") or n.startswith(bl + " "):
            if not best or b["aed"] > best[1]["aed"]:
                best = (brand, b)
    return best


def hook_developer(c: Ctx, developer: str, area: str | None, launch: bool) -> dict | None:
    m = match_brand(c, developer)
    a = c.stats["areas"].get(area) if area else None
    figs, dek = [], ""
    if m and m[1]["deals"] >= 3:
        brand, b = m
        figs += [{"value": short_money(b["aed"]), "label": f"AED sold by {brand[:14]}"},
                 {"value": f"{b['deals']:,}", "label": f"{brand[:16]} sales"}]
        dek = f"{brand} sold AED {short_money(b['aed'])} of property across {b['deals']:,} DLD-registered deals {c.wk}."
    listed = c.market(LISTED.get(developer, ""))
    if listed:
        figs.append({"value": signed(listed["change"]), "label": f"{developer} shares, week"})
        dek += f" Its shares are {moved(listed['change'])} over the past week."
    if a and a["deals"] >= 10:
        figs.append({"value": f"{a['deals']:,}", "label": f"{area[:18]} sales"})
        dek += f" {area} recorded {a['deals']:,} sales in the same week."
    if len(figs) < 2:
        return None
    return {"figs": figs[:3], "dek": dek.strip(), "place_title": area or developer, "area": area,
            "icon": "d-crane" if launch else "d-buildings",
            "place_sub": ("NEW LAUNCH" if launch else developer.upper()) + (f" · {a['deals']:,} SALES" if a else ""),
            "photo_topic": "construction", "strength": 0}


LIFE_SUB = {"events": "WHAT'S ON", "outdoors": "OUT AND ABOUT", "food": "EAT AND DRINK", "culture": "CULTURE",
            "rankings": "DUBAI ON THE WORLD STAGE", "transport": "GETTING AROUND", "tourism": "VISIT DUBAI",
            "family": "FAMILY DAYS OUT", "sport": "SPORT", "openings": "NEW IN DUBAI"}


LIFE_PHOTO = {"rankings": "skyline", "openings": "skyline", "transport": "metro", "food": "creek", "culture": "creek",
              "events": "skyline", "tourism": "tourism", "outdoors": "tourism", "sport": "tourism", "family": "tourism"}


def hook_pulse(c: Ctx, theme: str, variant: int = 0) -> dict | None:
    """For a Dubai life story with no place to tie it to: people moving in, staying and buying, in the same week.
    Three versions, so the day's Dubai life stories don't repeat the same figures."""
    cur = c.stats["city"].get("cur") or {}
    if not cur.get("deals"):
        return None
    new, total = cur.get("new_leases") or 0, cur.get("leases") or 0
    renew = total - new if total else 0
    share = round(100 * cur["offplan"] / cur["deals"])
    v = variant % 3
    if v == 1 and renew and new:
        figs = [{"value": f"{renew:,}", "label": "Tenancies renewed"}, {"value": f"{new:,}", "label": "New tenancies"},
                {"value": f"{round(100 * renew / total)}%", "label": "Share renewed"}]
        dek = f"{renew:,} Dubai tenants renewed their leases {c.wk}, and {new:,} new tenancies were signed."
    elif v == 2 or not new:
        figs = [{"value": short_money(cur["aed"]), "label": "AED of homes bought"}, {"value": f"{cur['deals']:,}", "label": "Sales"},
                {"value": f"{share}%", "label": "Bought off-plan"}]
        dek = f"Buyers spent AED {short_money(cur['aed'])} on {cur['deals']:,} Dubai properties {c.wk}, {share}% of them off-plan."
    else:
        figs = [{"value": f"{new:,}", "label": "New tenancies"}, {"value": f"{cur['deals']:,}", "label": "Homes and plots sold"},
                {"value": f"{share}%", "label": "Bought off-plan"}]
        dek = f"Dubai registered {new:,} new tenancies and {cur['deals']:,} property sales {c.wk}."
    return {"figs": figs, "dek": dek, "place_title": "Dubai life", "photo_topic": LIFE_PHOTO.get(theme, "tourism"),
            "icon": "d-sun-horizon",
            "place_sub": LIFE_SUB.get(theme, "WHY DUBAI"), "strength": 0}


def life_candidates(life: list, stats: dict, week: dict, now: dt.datetime, limit: int = 3) -> list[dict]:
    """The best few Dubai life stories for the top slot: a positive story, a picture and our own figures."""
    if not life or not stats or not week:
        return []
    c = Ctx(stats, [], week)
    places = place_index(stats)
    out = []
    for n in life:
        text = (n.get("text") or "").strip()
        t = parse_time(n.get("date"))
        if not text or not t or BLOCK.search(text) or int(n.get("tone") or 0) < 3:
            continue
        hours = (now - t).total_seconds() / 3600
        if hours > LAUNCH_MAX_HOURS or hours < -2:
            continue
        theme = n.get("theme") or "openings"
        place = find_place(text, places)
        h = hook_area(c, place) if place else None
        if h:
            h["place_sub"] = f"{LIFE_SUB.get(theme, 'WHY DUBAI')} · {h['place_sub'].split(' · ')[0]}"
            h["icon"] = "d-sun-horizon"
        else:
            h = hook_pulse(c, theme, len(out))
        if not h:
            continue
        via = n.get("via") or ""
        source = (f"{n.get('source')} on YouTube" if via == "youtube" else
                  via.split(":", 1)[1] if via.startswith("google_news:") else n.get("source") or n.get("tag") or "")
        score = 40 + 3 * int(n.get("tone") or 3) + max(0.0, 10 * (1 - hours / LAUNCH_MAX_HOURS)) + (5 if via == "youtube" else 0)
        st = _news_story(sid("life", n.get("url") or text), text, source, n.get("url"), t, "life", f"life:{theme}", h, score,
                         n.get("summary"))
        st["youtube"] = n.get("url") if via == "youtube" else None
        st["developer"] = n.get("source") or ""
        out.append(st)
    out.sort(key=lambda s: -s["score"])
    seen, keep = set(), []
    for s in out:
        if s["group"] not in seen:
            seen.add(s["group"])
            keep.append(s)
    return keep[:limit]


# ----------------------------------------------------------------------------- news candidates


def _tokens(s: str) -> set:
    return {w for w in re.findall(r"[a-z0-9]+", s.lower()) if len(w) > 3}


def news_candidates(news: list, devs: list, markets: list, stats: dict, week: dict, now: dt.datetime) -> list[dict]:
    if not stats or not week:
        return []
    c = Ctx(stats, markets, week)
    places = place_index(stats)
    toks = [_tokens(n.get("text", "")) for n in news]
    out = []

    for i, n in enumerate(news):
        text, topic = (n.get("text") or "").strip(), n.get("topic") or ""
        t = parse_time(n.get("date"))
        if not text or not t or BLOCK.search(text) or NOT_UAE_STORY.search(text):
            continue
        hours = (now - t).total_seconds() / 3600
        if hours > NEWS_MAX_HOURS or hours < -2:
            continue
        kind = route(text, topic)
        place = find_place(text, places) if topic not in ("oil", "shipping", "rates", "region") else None
        if topic == "region" and kind not in ("oil", "shipping", "markets", "adx"):
            continue
        if kind not in ("oil", "fuel", "shipping", "rates") and not UAE.search(text) and not place:
            continue
        if kind == "dwc":
            h = hook_area(c, "Dubai South")
            if h:
                h["photo_topic"] = "airport-dwc"
        elif place:
            h = hook_area(c, place)
        elif kind in ("oil", "fuel", "shipping"):
            h = hook_energy(c, {"oil": "oil", "fuel": "road", "shipping": "port"}[kind])
        elif kind == "rates":
            h = hook_rates(c)
        elif kind in ("markets", "adx"):
            h = hook_markets(c, kind == "adx")
        elif kind == "city":
            h = hook_city(c, text)
        else:
            h = None
        if not h:
            continue
        group = {"oil": "energy", "fuel": "energy", "shipping": "energy"}.get(kind, kind or "place")
        if place or kind == "dwc":
            group = f"area:{h.get('area')}"
        base = {"property": 58, "projects": 52, "travel": 52, "rates": 50, "oil": 46, "shipping": 46,
                "economy": 38}.get(topic, 38)
        coverage = sum(1 for j, o in enumerate(toks) if j != i and toks[i] and
                       len(toks[i] & o) / max(1, len(toks[i] | o)) >= 0.3)
        source = (n.get("source") or n.get("tag") or "").strip()
        score = (base + max(0.0, 20 * (1 - hours / NEWS_MAX_HOURS)) + min(12, 4 * coverage)
                 + (8 if source.lower() in AUTHORITY else 0) + (6 if h["strength"] >= 10 else 3 if h["strength"] >= 3 else 0))
        # what our figures are about, when that is the story's own subject; None = only the story's own text will do
        about = {"oil": "oil", "fuel": "oil", "rates": "rates", "markets": "markets", "adx": "markets", "city": "property"}.get(kind)
        if place or kind == "dwc":
            about = "property" if topic in ("property", "projects") else None
        out.append(_news_story(sid("news", n.get("url") or text), text, source, n.get("url"), t, topic, group, h, score,
                               n.get("summary"), about))

    for d in devs:
        text = (d.get("text") or "").strip()
        t = parse_time(d.get("date"))
        launch = d.get("kind") == "launch"
        if not text or not t or BLOCK.search(text):
            continue
        hours = (now - t).total_seconds() / 3600
        if hours > (LAUNCH_MAX_HOURS if launch else NEWS_MAX_HOURS) or hours < -2:
            continue
        developer = d.get("source") or d.get("tag") or ""
        place = find_place(text, places)
        h = hook_developer(c, developer, place, launch)
        if not h:
            continue
        via = d.get("via") or ""
        source = f"{developer} on YouTube" if via == "youtube" else (
            via.split(":", 1)[1] if via.startswith("google_news:") else developer)
        span = LAUNCH_MAX_HOURS if launch else NEWS_MAX_HOURS
        score = (56 if launch else 38) + max(0.0, 15 * (1 - hours / span)) + (4 if place else 0)
        st = _news_story(sid("dev", d.get("url") or text), text, source, d.get("url"), t,
                         "launch" if launch else "developer", f"dev:{developer.lower()}", h, score,
                         d.get("summary"),
                         # their DLD sales belong under their own news, not under another company's project in their district
                         "property" if d.get("via") in ("site", "youtube") or text.lower().startswith(developer.lower()) else None)
        st["youtube"] = d.get("url") if via == "youtube" else None
        st["developer"] = developer
        out.append(st)

    # one story per group (the same figures twice in a day is a repeat), best first
    out.sort(key=lambda s: -s["score"])
    seen, keep = set(), []
    for s in out:
        if s["group"] in seen:
            continue
        seen.add(s["group"])
        keep.append(s)
    return keep


def _news_story(id_, text, source, url, t, topic, group, h, score, summary=None, about=None) -> dict:
    return {"id": id_, "kind": "news", "topic": topic, "group": group, "headline": text, "source": source,
            "published": iso(t), "url": url if str(url or "").startswith("https://") else None,
            "dek": h["dek"], "figs": h["figs"], "place_title": h["place_title"], "place_sub": h["place_sub"],
            "icon": h.get("icon", "d-map-pin"), "area": h.get("area"), "photo_topic": h.get("photo_topic"),
            "score": round(min(100.0, score), 1), "summary": summary or "", "about": about}


# ----------------------------------------------------------------------------- photos


def _media():
    try:
        import media
        return media
    except Exception:
        return None


def attach_photo(s: dict) -> dict:
    """Area photo for a place story; the developer's video still for a launch; a topic photo otherwise.
    With none, the page draws a skyline for the place, which is honest about having no picture."""
    m = _media()
    photo = None
    if m:
        try:
            if s.get("youtube"):
                photo = m.youtube_thumb(s["youtube"], s.get("developer") or "")
            if not photo and s.get("area") and not (s.get("photo_topic") or "").startswith("airport"):
                photo = m.area_photo(s["area"])
            if not photo and s.get("photo_topic"):
                photo = m.topic_photo(s["photo_topic"])
        except Exception as e:
            print(f"  photo for {s.get('id')}: {type(e).__name__}: {e}", flush=True)
            photo = None
    elif s.get("area"):
        info = load_json(ROOT / "public" / "img" / "areas" / "credits.json", {}).get(s["area"])
        if info and (ROOT / "public" / info["file"]).exists():
            photo = {"file": info["file"], "credit": info["credit"]}
    s["photo"] = photo
    return s


# ----------------------------------------------------------------------------- hand-picked extras


def build_reach() -> list[dict]:
    """The hand-picked stories in config/reach.json, each with its picture. The page decides how many to show."""
    m, out = _media(), []
    for p in load_json(ROOT / "pipeline" / "config" / "reach.json", {}).get("stories") or []:
        if p.get("photo"):
            credits = load_json(ROOT / "public" / p["photo"].rsplit("/", 1)[0] / "credits.json", {})
            photo = next(({"file": e["file"], "credit": e.get("credit") or ""} for e in credits.values()
                          if isinstance(e, dict) and e.get("file") == p["photo"]), None)
        else:
            photo = m.youtube_thumb(p.get("url"), p.get("channel") or "") if m else None
        if photo:
            out.append({"id": sid(p["kind"], p.get("url") or p["headline"]), "chip": p.get("chip"), "headline": p["headline"],
                        "source": p["source"], "published": p["published"], "url": p.get("url"), "dek": p["dek"],
                        "figs": p.get("figs") or [], "place_title": p["place"], "place_sub": p["sub"],
                        "icon": p.get("icon") or "d-map-pin", "photo": photo})
    return out


# ----------------------------------------------------------------------------- DLD candidates, normalised


def dld_story(c: dict) -> dict:
    hint = c.get("photo_hint") or {}
    day = c.get("date")
    try:
        d = dt.date.fromisoformat(str(day))
        weekly = c.get("kind") in ("mover", "rents", "citywide") or d.weekday() == 6   # week-end date = a weekly story
        kicker = f"DLD · WEEK TO {day_label(d).upper()}" if weekly else f"DLD · {DAYS[d.weekday()].upper()} {day_label(d).upper()}"
    except ValueError:
        kicker = "DLD"
    return {"id": c["id"], "kind": c.get("kind", "area"), "topic": "property",
            "group": f"area:{hint['area']}" if hint.get("area") else f"dld:{c.get('kind')}",
            "headline": c["headline"], "source": None, "kicker": kicker, "dek": c.get("dek", ""),
            "figs": (c.get("figs") or [])[:3], "place_title": c.get("place_title") or hint.get("area") or "Dubai",
            "place_sub": c.get("place_sub", ""), "icon": "d-map-pin" if hint.get("area") else "d-buildings",
            "area": hint.get("area"), "photo_topic": hint.get("topic") if not hint.get("area") else None,
            "score": float(c.get("score", 0)), "date": day}


# ----------------------------------------------------------------------------- ranking and the hourly schedule


PATTERN = ["news", "dld", "life", "dld", "news", "dld", "news", "life"]   # about 1 in 4 is Dubai life


def strand(s: dict) -> str:
    return "life" if s.get("topic") == "life" else "news" if s["kind"] == "news" else "dld"


def order(pool: list[dict]) -> list[dict]:
    """Interleave the three strands (DLD, news linked to our figures, Dubai life), best first within each,
    never the same topic or place twice running."""
    queues = {k: [s for s in pool if strand(s) == k] for k in ("dld", "news", "life")}
    out, i = [], 0
    while any(queues.values()):
        want = PATTERN[i % len(PATTERN)]
        i += 1
        q = queues[want] or queues["dld"] or queues["news"] or queues["life"]
        last = out[-1] if out else None
        pick = next((s for s in q if not last or (s["group"] != last["group"] and
                     (s["topic"] != last["topic"] or s["topic"] == "property"))), q[0])
        q.remove(pick)
        out.append(pick)
    return out


def day_hours(lead: str, seq: list[str], fixed: dict[int, str], start_hour: int) -> list[str]:
    """24 story ids for one day: the lead outside office hours, the sequence spread over the rest.
    Fewer stories than hours means each one stays up longer; a story never comes round twice."""
    hours = [lead] * 24
    for h, v in fixed.items():
        hours[h] = v
    free = [h for h in OFFICE if h >= start_hour and h not in fixed]
    k = min(len(seq), len(free))
    if k:
        base, extra = divmod(len(free), k)
        i = 0
        for n, story in enumerate(seq[:k]):
            for _ in range(base + (1 if n < extra else 0)):
                hours[free[i]] = story
                i += 1
    return hours


def build_top(dld_cands: list[dict], news_cands: list[dict], now: dt.datetime, as_of: str | None) -> dict | None:
    now = now.astimezone(DUBAI)
    today = now.date()
    pool = [dld_story(c) for c in dld_cands if c.get("headline")]
    pool = [s for s in pool if s["score"] >= MIN_SCORE["dld"]] + \
           [s for s in news_cands if s["score"] >= (MIN_SCORE["life"] if s["topic"] == "life" else MIN_SCORE["news"])]
    # the same place from DLD and from the news: keep the stronger one
    best: dict[str, dict] = {}
    for s in sorted(pool, key=lambda s: -s["score"]):
        if s["group"].startswith("area:") and s["group"] in best:
            continue
        best.setdefault(s["group"] if s["group"].startswith("area:") else s["id"], s)
    prev = load_json(STATEFILE, {})
    prev_stories = prev.get("stories", {})
    pool = story_text.apply(sorted(best.values(), key=lambda s: -s["score"]), prev_stories, BLOCK)
    if not pool:
        return None
    leads = [s for s in pool if s["kind"] == "lead"] or [s for s in pool if s["kind"] != "news"] or pool
    lead = leads[0]
    rest = order([s for s in pool if s is not lead])
    stories = {s["id"]: attach_photo(s) for s in [lead] + rest}

    # keep what has already been on screen today
    prev_stories = {k: v for k, v in prev_stories.items() if v.get("kind") != "news" or v.get("own_text")}
    prev_hours = []
    if prev.get("date") == today.isoformat():
        prev_hours = prev.get("hours", [])[:24]
    elif prev.get("date") == (today - dt.timedelta(days=1)).isoformat():
        prev_hours = prev.get("hours", [])[24:48]
    fixed = {h: v for h, v in enumerate(prev_hours) if h <= now.hour and v in (stories | prev_stories)}
    for v in fixed.values():
        stories.setdefault(v, prev_stories.get(v))
    shown = set(fixed.values())
    # fresh DLD data: its lead goes up at the next hour
    if prev.get("as_of") and as_of and as_of > prev["as_of"] and now.hour + 1 < 24 and lead["id"] not in shown:
        fixed[now.hour + 1] = lead["id"]
        shown.add(lead["id"])
    seq = [s["id"] for s in rest if s["id"] not in shown]
    hours_today = day_hours(lead["id"], seq, fixed, now.hour + 1)
    used = set(hours_today)
    unused = [s["id"] for s in rest if s["id"] not in used]
    hours_tomorrow = day_hours(lead["id"], unused if len(unused) >= 6 else [s["id"] for s in rest], {}, 0)
    hours = hours_today + hours_tomorrow

    schedule, last = [], None
    midnight = dt.datetime.combine(today, dt.time(0), DUBAI)
    for h, v in enumerate(hours):
        if v != last:
            schedule.append({"start": iso(midnight + dt.timedelta(hours=h)), "id": v})
            last = v
    keep = {e["id"] for e in schedule}
    stories = {k: v for k, v in stories.items() if k in keep and v}
    save_json(STATEFILE, {"date": today.isoformat(), "as_of": as_of, "hours": hours, "stories": stories})
    return {"lead": lead["id"], "schedule": schedule, "stories": stories, "pool": len(pool),
            "today": sum(1 for e in schedule if e["start"][:10] == today.isoformat())}
