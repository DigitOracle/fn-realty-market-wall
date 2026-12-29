"""Property zones of the wall, from the MotherDuck `najma` warehouse.

Sales come from `lk_dld_transactions` (DLD daily extract, current rows only).
The cards, top story and deal of the day use the latest complete DLD day.
Top developers and top areas use the seven days up to it. The MARKETS tape uses the latest complete Monday-to-Sunday
week against the week before: sales from DLD, rents from Ejari.
"""
from __future__ import annotations

import datetime as dt
import re
import statistics

import duckdb

from common import nice_case

SQFT = 10.7639

# Names people use. Keys are matched upper-case.
AREA_NAMES = {
    "MADINAT AL MATAAR": "Dubai South", "AL BARSHA SOUTH FOURTH": "JVC", "JUMEIRAH VILLAGE CIRCLE": "JVC",
    "AL BARSHA SOUTH FIFTH": "JVT", "JUMEIRAH VILLAGE TRIANGLE": "JVT", "AL BARSHAA SOUTH THIRD": "Arjan",
    "AL BARSHA SOUTH THIRD": "Arjan", "AL BARSHAA SOUTH SECOND": "Al Barsha South Second", "MARSA DUBAI": "Dubai Marina", "AL THANYAH FIFTH": "JLT",
    "JUMEIRAH LAKES TOWERS": "JLT", "BURJ KHALIFA": "Downtown Dubai", "AL HEBIAH FOURTH": "Sports City",
    "DUBAI SPORTS CITY": "Sports City", "AL HEBIAH FIFTH": "DAMAC Hills", "AL HEBIAH FIRST": "Motor City",
    "AL HEBIAH SIXTH": "DAMAC Hills 2", "HADAEQ SHEIKH MOHAMMED BIN RASHID": "Dubai Hills",
    "AL MERKADH": "Sobha Hartland", "NAD AL SHIBA FIRST": "Meydan", "AL KHAIRAN FIRST": "Creek Harbour",
    "ME'AISEM FIRST": "Production City", "DUBAI PRODUCTION CITY": "Production City",
    "AL WARSAN FIRST": "International City", "INTERNATIONAL CITY PH 1": "International City",
    "INTERNATIONAL CITY PH 2 & 3": "International City 2", "JABAL ALI FIRST": "Jebel Ali",
    "DOWN TOWN JABAL ALI": "Downtown Jebel Ali", "DUBAI INVESTMENT PARK FIRST": "DIP",
    "DUBAI INVESTMENT PARK SECOND": "DIP 2", "AL GOZE INDUSTRIAL SECOND": "Al Quoz Industrial",
    "JABAL ALI INDUSTRIAL SECOND": "Jebel Ali Industrial", "DUBAI LAND RESIDENCE COMPLEX": "Dubailand Residence Complex",
    "AL ROWAIYAH FIRST": "Al Rowaiyah", "AL YUFRAH 1": "Al Yufrah", "WADI AL SAFA 5": "Dubailand Residence Complex",
    "AL SAFOUH SECOND": "Al Sufouh", "PALM JUMEIRAH": "Palm Jumeirah", "NAKHLAT JUMEIRA": "Palm Jumeirah",
    "DUBAI CREEK HARBOUR": "Creek Harbour", "MOHAMMED BIN RASHID CITY": "MBR City",
    "EMIRATE LIVING": "Emirates Living", "SAMA AL JADAF": "Al Jaddaf", "JADDAF WATERFRONT": "Jaddaf Waterfront",
    # one name per place: DLD spells some areas two ways
    "DAMAC HILLS": "DAMAC Hills", "DAMAC HILLS 2": "DAMAC Hills 2", "AL JADAF": "Al Jaddaf",
    "MADINAT DUBAI ALMELAHEYAH": "Dubai Maritime City", "SOBHA HEARTLAND": "Sobha Hartland",
    "PALM JABAL ALI": "Palm Jebel Ali",
}

BRAND_PREFIX = {"REPORTAGE": "Reportage", "MAJID AL FUTTAIM": "Majid Al Futtaim", "EDEN HILLS": "Eden Hills",
                "DUBAI SOUTH": "Dubai South", "DUBAI CREEK HARBOUR": "Dubai Creek Harbour",
                "THE LAGOONS": "The Lagoons", "ISLAND OASIS": "Island Oasis"}
LEGAL = re.compile(r"\b(L\.?\s?L\.?\s?C\.?|S\.?\s?O\.?\s?C\.?|S\.?P\.?C\.?|P\.?J\.?S\.?C\.?|LIMITED|LTD\.?|CO\.?|"
                   r"SOLE PROPRIETORSHIP|BUYING AND SELLING OF REAL ESTATE|REAL ESTATE DEVELOPMENTS?|DEVELOPMENTS?|PHASE [A-Z0-9]+|FZE|FZCO)\b", re.I)


def area_name(raw: str | None) -> str:
    if not raw:
        return "Dubai"
    key = re.sub(r"\s+", " ", raw).strip().upper()
    return AREA_NAMES.get(key) or nice_case(key) if raw.isupper() else AREA_NAMES.get(key, raw.strip())


def brand_name(raw: str | None) -> str:
    if not raw:
        return "Other"
    up = raw.upper()
    for prefix, name in BRAND_PREFIX.items():
        if up.startswith(prefix):
            return name
    if raw.isupper() and " " not in raw.strip() and len(raw.strip()) <= 8:
        return raw.strip()  # DAMAC, IRTH, GRID: reviewed short brands stay as written
    name = LEGAL.sub(" ", raw)
    name = re.sub(r"[-,()]+|\bS\.?o\.?c\b\.?", " ", name, flags=re.I)
    name = re.sub(r"\s+", " ", name).strip()
    if re.fullmatch(r"(?:[A-Z] ){1,4}[A-Z]", name):  # 'A M E' -> 'AME'
        name = name.replace(" ", "")
    return (nice_case(name) if name.isupper() else name) or nice_case(raw)


def initials(name: str, taken: set | None = None) -> str:
    words = [w for w in re.split(r"[\s&]+", name) if w and w[0].isalnum()]
    if len(words) == 1:
        w = words[0].upper()
        options = [w[:2]] + [w[0] + c for c in w[2:] if c not in "AEIOU"] + [w[0] + c for c in w[2:]]
    else:
        options = [(words[0][0] + words[1][0]).upper(), words[0][:2].upper()]
    for o in options:
        if taken is None or o not in taken:
            if taken is not None:
                taken.add(o)
            return o
    return options[0]


def pct(a: float, b: float) -> float | None:
    return None if not b else round(100.0 * (a - b) / b, 1)


def connect():
    return duckdb.connect("md:najma")


def load(con) -> None:
    """Copy the last 120 days of current DLD rows into a local temp table, typed."""
    con.execute("""
        CREATE OR REPLACE TEMP TABLE tx AS
        SELECT TRY_CAST(INSTANCE_DATE AS TIMESTAMP)::DATE AS d, GROUP_EN AS grp, IS_OFFPLAN_EN AS reg,
               AREA_EN AS area, PROP_TYPE_EN AS ptype, PROP_SB_TYPE_EN AS sub,
               TRY_CAST(TRANS_VALUE AS DOUBLE) AS v, TRY_CAST(PROCEDURE_AREA AS DOUBLE) AS sqm,
               ROOMS_EN AS rooms, PROJECT_EN AS project
        FROM main.lk_dld_transactions
        WHERE recorded_to IS NULL AND NOT coalesce(vanished, false)
          AND TRY_CAST(INSTANCE_DATE AS TIMESTAMP) >= current_date - 120""")
    con.execute("""
        CREATE OR REPLACE TEMP TABLE proj AS
        SELECT upper(trim(p.name_en)) AS pkey, arg_max(coalesce(b.brand_display, b.developer_name_en), p.registered_units) AS brand
        FROM main.lk_d_project p JOIN main.lk_developer_brand b ON b.developer_number = p.developer_number
        WHERE p.name_en IS NOT NULL GROUP BY 1""")


def latest_complete_day(con) -> tuple[dt.date, list]:
    rows = con.execute("""
        SELECT d, count(*), sum(v), count(*) FILTER (WHERE reg='Off-Plan'), count(*) FILTER (WHERE reg='Ready')
        FROM tx WHERE grp='Sales' AND d IS NOT NULL GROUP BY 1 ORDER BY 1""").fetchall()
    last = rows[-1][0]
    working = [r[1] for r in rows if r[0] > last - dt.timedelta(days=35) and r[1] >= 150]
    floor = 0.7 * statistics.median(working) if working else 0
    for r in reversed(rows):
        if r[1] >= floor:
            return r[0], rows
    return last, rows


def history(con, day: dt.date) -> dict:
    """Sales by type for the page's own week, month and off-plan cards. Each transaction counts once: July and August 2026 were
    loaded from two sources, so their rows are in the warehouse twice.

    days    the last 70 up to `day`: [day, off-plan sales, their AED, ready sales, their AED, mortgages, gifts]
    months  the last 8, the current one so far: [month, off-plan sales, all sales]"""
    con.execute("""
        CREATE OR REPLACE TEMP TABLE hist AS
        SELECT DISTINCT ON (TRANSACTION_NUMBER, GROUP_EN) TRY_CAST(INSTANCE_DATE AS TIMESTAMP)::DATE AS d, GROUP_EN AS grp,
               IS_OFFPLAN_EN AS reg, TRY_CAST(TRANS_VALUE AS DOUBLE) AS v
        FROM main.lk_dld_transactions
        WHERE recorded_to IS NULL AND NOT coalesce(vanished, false)
          AND TRY_CAST(INSTANCE_DATE AS TIMESTAMP) >= date_trunc('month', current_date) - INTERVAL 7 MONTH
        ORDER BY TRANSACTION_NUMBER, GROUP_EN, recorded_from DESC""")
    days = con.execute("""
        SELECT d, count(*) FILTER (WHERE grp='Sales' AND reg='Off-Plan'), sum(v) FILTER (WHERE grp='Sales' AND reg='Off-Plan'),
               count(*) FILTER (WHERE grp='Sales' AND reg IS DISTINCT FROM 'Off-Plan'), sum(v) FILTER (WHERE grp='Sales' AND reg IS DISTINCT FROM 'Off-Plan'),
               count(*) FILTER (WHERE grp='Mortgage'), count(*) FILTER (WHERE grp ILIKE 'gift%')
        FROM hist WHERE d > ?::DATE - 70 AND d <= ? GROUP BY 1 ORDER BY 1""", [day, day]).fetchall()
    months = con.execute("""
        SELECT strftime(d, '%Y-%m'), count(*) FILTER (WHERE reg='Off-Plan'), count(*)
        FROM hist WHERE grp='Sales' AND d <= ? GROUP BY 1 ORDER BY 1""", [day]).fetchall()
    return {"days": [[str(r[0]), *(round(x or 0) for x in r[1:])] for r in days], "months": [list(r) for r in months]}


def build(con=None) -> dict:
    con = con or connect()
    load(con)
    day, daily = latest_complete_day(con)
    by_day = {r[0]: r for r in daily}
    weekday = day.strftime("%A")
    today = by_day[day]
    same_wd = [by_day[day - dt.timedelta(days=7 * k)] for k in range(1, 5) if day - dt.timedelta(days=7 * k) in by_day]
    norm_deals = sum(r[1] for r in same_wd) / max(len(same_wd), 1)
    norm_aed = sum(r[2] for r in same_wd) / max(len(same_wd), 1)
    work = [by_day[d] for d in sorted(by_day) if d <= day and by_day[d][1] >= 150]
    offplan_share = round(100 * today[3] / today[1]) if today[1] else 0
    share_hist = [100 * r[3] / r[1] for r in work[-21:-1]]

    cards = {
        "aed": {"value": today[2], "vs_normal_pct": pct(today[2], norm_aed), "weekday": weekday,
                "series": [{"d": str(r[0]), "v": r[2]} for r in work[-10:]]},
        "deals": {"value": today[1], "normal": round(norm_deals), "vs_normal_pct": pct(today[1], norm_deals),
                  "weekday": weekday, "series": [{"d": str(r[0]), "v": r[1]} for r in work[-7:]],
                  "seconds_per_deal": round(8 * 3600 / today[1]) if today[1] else None},
        "offplan": {"share": offplan_share, "offplan": today[3], "ready": today[4],
                    "four_week_high": bool(share_hist) and offplan_share > max(share_hist)},
    }

    prev = [day - dt.timedelta(days=7 * k) for k in range(1, 5)]
    areas = con.execute("""
        SELECT area, count(*) n, count(*) FILTER (WHERE reg='Off-Plan') op, count(*) FILTER (WHERE v < 1000000) sub1m
        FROM tx WHERE grp='Sales' AND d = ? GROUP BY 1 ORDER BY n DESC""", [day]).fetchall()
    normal = dict(con.execute("""
        SELECT area, count(*) / 4.0 FROM tx WHERE grp='Sales' AND d IN (?, ?, ?, ?) GROUP BY 1""", prev).fetchall())
    merged: dict[str, list] = {}
    for a, n, op, s in areas:  # two DLD areas can share a popular name
        m = merged.setdefault(area_name(a), [0, 0, 0, 0.0])
        m[0] += n; m[1] += op; m[2] += s; m[3] += normal.get(a, 0)
    top = [{"area": k, "deals": v[0], "offplan_share": round(100 * v[1] / v[0]), "under_1m_share": round(100 * v[2] / v[0]),
            "vs_normal_pct": pct(v[0], v[3])} for k, v in sorted(merged.items(), key=lambda kv: -kv[1][0])[:5]]
    story = top_story(top, cards, weekday)

    deal = con.execute("""
        SELECT area, project, sub, rooms, reg, v, sqm FROM tx
        WHERE grp='Sales' AND d = ? AND sub IN ('Flat', 'Villa') ORDER BY v DESC LIMIT 1""", [day]).fetchone()
    deal_of_day = None
    if deal:
        area, proj, sub, rooms, reg, worth, sqm = deal
        kind = {"Flat": "apartment", "Villa": "villa"}.get(sub, "home")
        beds = (rooms or "").strip()
        beds = "studio" if beds.lower() == "studio" else re.sub(r"\s*B/R", "-bed", beds) if "B/R" in beds else ""
        deal_of_day = {
            "title": " · ".join(x for x in [area_name(area), f"{beds} {kind}".strip(),
                                             "off-plan" if reg == "Off-Plan" else "ready"] if x),
            "project": nice_case(proj) if proj and proj.isupper() else proj, "aed": worth,
            "size_sqft": round(sqm * SQFT) if sqm else None,
            "aed_per_sqft": round(worth / (sqm * SQFT)) if sqm else None,
        }

    developers = top_developers(con, day, day)
    matched = sum(d["deals"] for d in developers)

    w = compare_weeks(con, day)
    markets = weekly_lines(con, w)
    rents = rent_lines(con, w)
    return {
        "as_of": str(day), "weekday": weekday, "latest_loaded": str(daily[-1][0]),
        "cards": cards, "top_areas": top, "story": story, "deal": deal_of_day, "developers": developers,
        "leaders": leaders(con, day),
        "history": history(con, day),
        "developer_coverage": {"matched_deals_top7": matched, "all_deals": today[1]},
        "tape": markets[:5] + rents[:2] + _interleave(markets[5:], rents[2:]),
        "week": {k: str(v) for k, v in w.items()},
    }


def _top_by_value(rows: list, name) -> list[dict]:
    """The seven biggest by sales value. Two DLD spellings can share one name, so names are merged before ranking."""
    merged: dict[str, list] = {}
    for raw, aed, n in rows:
        m = merged.setdefault(name(raw), [0.0, 0])
        m[0] += aed or 0; m[1] += n
    return [{"name": k, "aed": v[0], "deals": v[1]} for k, v in sorted(merged.items(), key=lambda kv: -kv[1][0])[:7]]


def top_developers(con, start: dt.date, end: dt.date) -> list[dict]:
    out = _top_by_value(con.execute("""
        SELECT p.brand, sum(t.v), count(*) FROM tx t JOIN proj p ON p.pkey = upper(trim(t.project))
        WHERE t.grp='Sales' AND t.d BETWEEN ? AND ? GROUP BY 1""", [start, end]).fetchall(), brand_name)
    taken: set = set()
    return [{**d, "initials": initials(d["name"], taken)} for d in out]


def leaders(con, day: dt.date) -> dict:
    """Top developers and top areas over the seven days up to the latest complete one.

    Not a single day: on one day a 7-name list keeps only 2 or 3 names from the day before, and a name can be there
    on one deal. Seven days keep 5 or 6, and the list still moves every working day."""
    start = day - dt.timedelta(days=6)
    areas = con.execute("""
        SELECT area, sum(v), count(*) FROM tx
        WHERE grp='Sales' AND d BETWEEN ? AND ? AND area IS NOT NULL GROUP BY 1""", [start, day]).fetchall()
    return {"start": str(start), "end": str(day), "developers": top_developers(con, start, day),
            "areas": _top_by_value(areas, area_name)}


def _interleave(a: list, b: list) -> list:
    out = []
    for i in range(max(len(a), len(b))):
        out += a[i:i + 1] + b[i:i + 1]
    return out


WORDS = {10: "All", 9: "Nine in ten", 8: "Eight in ten", 7: "Seven in ten", 6: "Six in ten", 5: "Half",
         4: "Four in ten", 3: "Three in ten", 2: "Two in ten", 1: "One in ten", 0: "Almost none"}


def top_story(top: list[dict], cards: dict, weekday: str) -> dict:
    if not top:
        return {"headline": "Dubai property sales", "dek": "", "area": None, "areas": []}
    lead = top[0]
    if cards["offplan"]["four_week_high"]:
        headline = f"Off-plan share hits a four-week high as {lead['area']} leads the city"
    elif lead["vs_normal_pct"] is not None and lead["vs_normal_pct"] >= 40:
        headline = f"{lead['area']} runs {lead['vs_normal_pct']:.0f}% above a normal {weekday}"
    else:
        headline = f"{lead['area']} leads Dubai sales with {lead['deals']} deals"
    under = lead["under_1m_share"]
    under_txt = ("most under AED 1 million" if under >= 60 else "about half under AED 1 million" if under >= 45
                 else f"{under}% under AED 1 million")
    follow = [t["area"] for t in top[1:3]]
    dek = f"{WORDS[round(lead['offplan_share'] / 10)]} homes sold in {lead['area']} were off-plan, {under_txt}."
    if follow:
        dek += f" {' and '.join(follow)} follow{'s' if len(follow) == 1 else ''}."
    dek += f" Citywide, {cards['offplan']['share']}% of sales were off-plan."
    return {"headline": headline, "dek": dek, "area": lead["area"],
            "areas": [{"area": t["area"], "deals": t["deals"]} for t in top[:3]]}


def _week_bounds(day: dt.date) -> tuple[dt.date, dt.date]:
    end = day - dt.timedelta(days=(day.weekday() + 1) % 7)  # last Sunday on or before
    return end - dt.timedelta(days=6), end


def compare_weeks(con, day: dt.date) -> dict:
    """The latest complete Mon-Sun week with a full set of working days, against the latest earlier week with as many.

    A working day has 150+ sales. A week with a public holiday (National Day, Eid) is never compared with a
    full week: if the latest week is short, the comparison steps back to the last full week, and a short week
    is skipped as the base, so a holiday never shows up as a market move."""
    start, end = _week_bounds(day)
    counts = dict(con.execute("SELECT d, count(*) FROM tx WHERE grp='Sales' GROUP BY 1").fetchall())
    def working(s: dt.date) -> int:
        return sum(1 for i in range(7) if counts.get(s + dt.timedelta(days=i), 0) >= 150)
    typical = max(working(start - dt.timedelta(days=7 * k)) for k in range(6))
    latest = start
    for _ in range(3):
        if working(start) >= typical:
            break
        start -= dt.timedelta(days=7)
    need = working(start)
    base = start - dt.timedelta(days=7)
    for k in range(1, 6):
        cand = start - dt.timedelta(days=7 * k)
        if working(cand) >= need:
            base = cand
            break
    return {"start": start, "end": start + dt.timedelta(days=6), "base_start": base, "base_end": base + dt.timedelta(days=6),
            "label": "WEEK ON WEEK" if start == latest and base == start - dt.timedelta(days=7) else "VS LAST FULL WEEK"}


def _line(label: str, now: float, before: float, value: str | None = None, kind: str = "property") -> dict | None:
    change = pct(now, before)
    if change is None:
        return None
    return {"label": label, "value": value, "change": change, "unit": "%", "tier": 1, "kind": kind}


def weekly_lines(con, w: dict) -> list[dict]:
    rng = [w["start"], w["end"], w["base_start"], w["base_end"]]
    t = {r[0]: r for r in con.execute("""
        SELECT d >= $1 AS cur,
          count(*) FILTER (WHERE grp='Sales' AND reg='Off-Plan'),
          count(*) FILTER (WHERE grp='Sales' AND reg='Ready'),
          count(*) FILTER (WHERE grp='Mortgage'),
          sum(v) FILTER (WHERE grp='Sales'),
          median(v / sqm) FILTER (WHERE grp='Sales' AND sub IN ('Flat', 'Villa') AND sqm > 10)
        FROM tx WHERE d BETWEEN $1 AND $2 OR d BETWEEN $3 AND $4 GROUP BY 1""", rng).fetchall()}
    lines: list[dict] = []
    if True in t and False in t:
        c, p = t[True], t[False]
        for row in (_line("OFF-PLAN SALES", c[1], p[1], f"{c[1]:,}"), _line("READY SALES", c[2], p[2], f"{c[2]:,}"),
                    _line("MORTGAGES", c[3], p[3], f"{c[3]:,}"), _line("SALES VALUE", c[4], p[4], f"AED {c[4] / 1e9:.1f}bn"),
                    _line("PRICE PER SQ FT", c[5], p[5], f"AED {c[5] / SQFT:,.0f}")):
            if row:
                lines.append(row)
    seg = con.execute("""
        SELECT area, reg, count(*) FILTER (WHERE d >= $1) cur, count(*) FILTER (WHERE d <= $4) prev
        FROM tx WHERE grp='Sales' AND (d BETWEEN $1 AND $2 OR d BETWEEN $3 AND $4) GROUP BY 1, 2
        HAVING cur >= 20 AND prev >= 20 ORDER BY cur DESC LIMIT 30""", rng).fetchall()
    for area, reg, cur, prev in seg:
        kind = "OFF-PLAN" if reg == "Off-Plan" else "READY"
        row = _line(f"{kind} · {area_name(area).upper()}", cur, prev, f"{cur:,} deals")
        if row:
            lines.append(row)
    return lines


def rent_lines(con, w: dict) -> list[dict]:
    """Ejari leases (lk_dld_rents, one row per contract): mix-adjusted median rent by area and bedrooms."""
    rng = [w["start"], w["end"], w["base_start"], w["base_end"]]
    con.execute(f"""
        CREATE OR REPLACE TEMP TABLE rent AS
        SELECT TRY_CAST(REGISTRATION_DATE AS TIMESTAMP)::DATE AS d, VERSION_EN AS version, AREA_EN AS area,
               trim(PROP_SUB_TYPE_EN) || ':' || coalesce(ROOMS, CASE
                 WHEN TRY_CAST(ACTUAL_AREA AS DOUBLE) < 50 THEN 's<50' WHEN TRY_CAST(ACTUAL_AREA AS DOUBLE) < 80 THEN 's<80'
                 WHEN TRY_CAST(ACTUAL_AREA AS DOUBLE) < 120 THEN 's<120' WHEN TRY_CAST(ACTUAL_AREA AS DOUBLE) < 200 THEN 's<200'
                 ELSE 's200+' END) AS beds,
               TRY_CAST(ANNUAL_AMOUNT AS DOUBLE) AS amount
        FROM (
            -- One row per contract. Sep-Nov 2026 contracts were delivered twice, once with USAGE_EN and once without
            -- (different row fingerprints), so the same lease can appear as two current rows; keep the one with usage.
            SELECT DISTINCT ON (REGISTRATION_DATE, START_DATE, END_DATE, VERSION_EN, AREA_EN, CONTRACT_AMOUNT, ANNUAL_AMOUNT,
                                ACTUAL_AREA, PROP_SUB_TYPE_EN, ROOMS, PROJECT_EN, TOTAL_PROPERTIES) *
            FROM main.lk_dld_rents
            WHERE recorded_to IS NULL
              AND TRY_CAST(REGISTRATION_DATE AS TIMESTAMP)::DATE BETWEEN DATE '{w["base_start"]}' AND DATE '{w["end"]}'
            ORDER BY REGISTRATION_DATE, START_DATE, END_DATE, VERSION_EN, AREA_EN, CONTRACT_AMOUNT, ANNUAL_AMOUNT,
                     ACTUAL_AREA, PROP_SUB_TYPE_EN, ROOMS, PROJECT_EN, TOTAL_PROPERTIES, USAGE_EN NULLS LAST)
        WHERE (USAGE_EN = 'Residential' OR (USAGE_EN IS NULL AND trim(PROP_SUB_TYPE_EN) IN ('Flat', 'Villa', 'Studio', 'Complex Villas', 'Penthouse', 'Duplex')))""")
    rows = con.execute("""
        WITH x AS (SELECT area, beds, d >= $1 AS cur, count(*) c, median(amount) r FROM rent
                   WHERE amount BETWEEN 10000 AND 5000000 AND (d BETWEEN $1 AND $2 OR d BETWEEN $3 AND $4) GROUP BY 1, 2, 3)
        SELECT a.area, a.c, a.r, b.c, b.r FROM x a JOIN x b ON a.area=b.area AND a.beds=b.beds AND a.cur AND NOT b.cur
        WHERE a.c >= 5 AND b.c >= 5""", rng).fetchall()
    per: dict[str, list[float]] = {}
    for area, c_now, r_now, c_prev, r_prev in rows:
        acc = per.setdefault(area_name(area), [0.0, 0.0, 0.0])
        acc[0] += c_now * (r_now / r_prev - 1); acc[1] += c_now; acc[2] += c_prev
    lines = []
    for area, (wsum, c_now, c_prev) in sorted(per.items(), key=lambda kv: -kv[1][1])[:24]:
        if c_now < 30 or c_prev < 30:
            continue
        change = round(100 * wsum / c_now, 1)
        if abs(change) > 15:  # a mix change, not a market move
            continue
        lines.append({"label": f"RENTS · {area.upper()}", "value": None, "change": change, "unit": "%",
                      "tier": 1, "kind": "rent"})
    cc = {r[0]: r for r in con.execute("""
        SELECT d >= $1, count(*) FILTER (WHERE version='New'), count(*) FILTER (WHERE version='Renewed')
        FROM rent WHERE d BETWEEN $1 AND $2 OR d BETWEEN $3 AND $4 GROUP BY 1""", rng).fetchall()}
    if True in cc and False in cc:
        for label, i in (("RENEWALS", 2), ("NEW LEASES", 1)):
            row = _line(label, cc[True][i] or 0, cc[False][i] or 0, f"{cc[True][i] or 0:,}", "rent")
            if row:
                lines.insert(0, row)
    return lines


def new_projects(con, limit: int = 6) -> list[dict]:
    """Recently registered projects and coming launches from the launch radar."""
    out = []
    for proj, dev, community, seen in con.execute("""
        SELECT project_name, developer_brand, community, first_seen FROM announced.announced_projects
        WHERE status='registered' AND first_seen IS NOT NULL ORDER BY first_seen DESC LIMIT ?""", [limit]).fetchall():
        dev_name = brand_name(dev)
        txt = nice_case(proj) + ("" if " by " in proj.lower() or dev_name.lower() in proj.lower() else f" by {dev_name}")
        if community:
            txt += f" in {nice_case(community)}"
        out.append({"tag": "NEW PROJECT", "text": txt + f", registered with DLD {seen:%d %b}",
                    "date": f"{seen}T12:00+04:00", "kind": "project", "source": "DLD", "dev": dev_name})
    for proj, dev, when, units in con.execute("""
        SELECT project_name, developer, launch_date, planned_units FROM announced.launch_truth
        WHERE status='coming_soon' AND launch_date >= current_date ORDER BY launch_date LIMIT 4""").fetchall():
        txt = nice_case(proj) + ("" if " by " in proj.lower() else f" by {brand_name(dev)}") + (f", {units:,} units" if units else "")
        out.append({"tag": "COMING SOON", "text": txt + f", expected {when:%b %Y}", "date": None, "kind": "project",
                    "source": "Launch radar", "dev": brand_name(dev)})
    return out
