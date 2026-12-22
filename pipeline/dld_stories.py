"""Top-story candidates from DLD data, for the rotating TOP STORY panel.

The panel changes every hour, so this module offers a pool of distinct stories about one DLD day
and one Monday-to-Sunday week (news stories come from elsewhere). Every number in a story is a
query result over the temp tables that dld.load() builds; nothing is estimated.

    import dld_stories
    pool = dld_stories.candidates(con)                 # latest complete DLD day
    pool = dld_stories.candidates(con, "2026-12-07")   # any day in the last 120

Guards, all deliberately conservative:
- an area needs 20+ sales on the day to carry a story; "normal" is the mean of the same weekday
  over the previous 4 weeks, leaving out weekend-thin and holiday days (under 150 sales citywide);
- when one project has half or more of an area's deals, the story is about that project;
- an area-day where 8+ ready deals share one price per sq m (35%+ of its deals) is treated as a
  bulk or portfolio transfer and gets no area story;
- developer totals are sales in that developer's projects (DLD does not split primary from
  resale), and only developers with a reviewed brand in lk_developer_brand are named.

Run on its own to print the pool:  python -I pipeline/dld_stories.py [YYYY-MM-DD ...]
"""
from __future__ import annotations

import datetime as dt
import math
import re
import sys
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

import duckdb

sys.path.insert(0, str(Path(__file__).resolve().parent))
import dld  # noqa: E402

WORKING_DAY = 150      # citywide sales below this mean a weekend or holiday (as in dld.py)
AREA_MIN = 20          # sales an area needs on the day to carry a story
SURGE_RATIO = 1.6      # times its normal for that weekday ...
SURGE_EXTRA = 10       # ... and at least this many sales above it
ONE_PROJECT = 0.5      # share of an area's deals that makes it a project story
BULK_MIN, BULK_SHARE = 8, 0.35
DEV_MIN_AED, DEV_MIN_DEALS = 50e6, 10
MOVER_MIN, MOVER_CHANGE = 20, 25.0
RENT_MIN, RENT_CHANGE = 30, 3.0
MAX_STORIES = 14

# DLD spellings that dld.area_name leaves apart from their popular name.
EXTRA_AREAS = {"AL JADAF": "Al Jaddaf"}
NUM_WORDS = {2: "two", 3: "three", 4: "four", 5: "five", 6: "six"}


# ---------- formatting ----------

def place(raw: str | None) -> str:
    key = re.sub(r"\s+", " ", raw or "").strip().upper()
    return EXTRA_AREAS.get(key) or dld.area_name(raw)


def num(x: float, nd: int = 0) -> str:
    """Rounded half up, as people round (16.5 -> 17), with thousands separators."""
    return f"{Decimal(str(x)).quantize(Decimal(1).scaleb(-nd), rounding=ROUND_HALF_UP):,}"


def half(x: float) -> int:
    return int(num(x).replace(",", ""))


def aed(x: float, fig: bool = False) -> str:
    """AED 1.35bn / AED 34.8M / AED 492M in text; AED 1.4bn / AED 35M in figures (max 9 characters)."""
    if x >= 1e9:
        b = x / 1e9
        return f"AED {num(b, 1 if fig or b >= 9.995 else 2)}bn"
    if x >= 1e6:
        m = x / 1e6
        return f"AED {num(m, 1)}M" if m < (9.95 if fig else 99.95) else f"AED {num(m)}M"
    return f"AED {num(x / 1e3)}k"


def signed(p: float) -> str:
    return ("+" if p > 0 else "-" if p < 0 else "") + num(abs(p), 0 if abs(p) >= 1 else 1) + "%"


def times(r: float) -> str:
    return f"{num(r, 1)} times" if r < 9.95 else f"{num(r)} times"


def short_date(d: dt.date) -> str:
    return f"{d.day} {d:%b}"


def proj_name(raw: str | None) -> str:
    name = re.sub(r"\s+", " ", raw or "").strip()
    if name.isupper():
        return dld.nice_case(name)
    if name.islower():
        return " ".join(w[:1].upper() + w[1:] for w in name.split(" "))
    return name


def dev_name(raw: str | None) -> str | None:
    """dld.brand_name, with spaced initials closed up ('Karma D D I' -> 'Karma DDI')."""
    if not raw:
        return None
    return re.sub(r"\b(?:[A-Z] )+[A-Z]\b", lambda m: m.group(0).replace(" ", ""), dld.brand_name(raw))


def with_dev(project: str, dev: str | None) -> str:
    if not dev or " by " in project.lower() or dev.lower() in project.lower():
        return project
    return f"{project} by {dev}"


def slug(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")


def fit(options, limit: int) -> str | None:
    for o in [options] if isinstance(options, str) else options:
        if o and len(o) <= limit:
            return o
    return None


def fig(value: str, labels) -> dict | None:
    label = fit(labels, 21)          # what fits a third of the panel
    ok = len(value) <= (9 if value.startswith("AED ") else 8)
    return {"value": value, "label": label} if ok and label else None


def story(kind: str, key: str, date: dt.date, headline, dek, figs: list, place_title: str, place_sub,
          photo: dict, score: float, fact: str | None = None) -> dict | None:
    """Build one candidate in the shape the page renders, or None if any part is too long."""
    h, d, sub = fit(headline, 75), fit(dek, 200), fit(place_sub, 32)
    if not (h and d and sub) or len(figs) != 3 or None in figs:
        return None
    return {"id": f"{kind}-{slug(key)}-{date}", "kind": kind, "topic": "property", "headline": h,
            "source": None, "dek": d, "figs": figs, "place_title": place_title, "place_sub": sub.upper(),
            "photo_hint": photo, "score": max(0, min(100, round(score))), "date": str(date),
            "_fact": fact or d}


# ---------- data ----------

def _prepare(con) -> None:
    try:
        con.execute("SELECT 1 FROM tx LIMIT 1")
        con.execute("SELECT 1 FROM proj LIMIT 1")
    except duckdb.Error:
        dld.load(con)
    areas = [r[0] for r in con.execute("SELECT DISTINCT area FROM tx WHERE area IS NOT NULL").fetchall()]
    con.execute("CREATE OR REPLACE TEMP TABLE _ds_amap (area VARCHAR, place VARCHAR)")
    con.executemany("INSERT INTO _ds_amap VALUES (?, ?)", [(a, place(a)) for a in areas])
    reviewed = [r[0] for r in con.execute("""
        SELECT DISTINCT brand_display FROM main.lk_developer_brand
        WHERE basis LIKE 'reviewed%' AND brand_display IS NOT NULL""").fetchall()]
    con.execute("CREATE OR REPLACE TEMP TABLE _ds_rb (brand VARCHAR)")
    con.executemany("INSERT INTO _ds_rb VALUES (?)", [(b,) for b in reviewed])
    con.execute("""
        CREATE OR REPLACE TEMP TABLE _ds_sx AS
        SELECT t.d, t.reg, t.sub, t.v, t.sqm, t.project, upper(trim(t.project)) AS pkey, m.place,
               p.brand, p.brand IN (SELECT brand FROM _ds_rb) AS reviewed
        FROM tx t JOIN _ds_amap m USING (area) LEFT JOIN proj p ON p.pkey = upper(trim(t.project))
        WHERE t.grp = 'Sales' AND t.d IS NOT NULL""")


def _context(con, day: dt.date) -> dict:
    city = {r[0]: r[1:] for r in con.execute("""
        SELECT d, count(*), sum(v), count(*) FILTER (WHERE reg = 'Off-Plan'), count(*) FILTER (WHERE v < 1e6)
        FROM tx WHERE grp = 'Sales' AND d IS NOT NULL GROUP BY 1""").fetchall()}
    prev = [day - dt.timedelta(days=7 * k) for k in range(1, 5)]
    prev = [p for p in prev if city.get(p, (0,))[0] >= WORKING_DAY]
    first = min(city)
    n, value, op, u1m = city.get(day, (0, 0.0, 0, 0))
    return {
        "con": con, "day": day, "wd": day.strftime("%A"), "prev": prev, "n": n, "aed": value or 0.0,
        "op_share": half(100 * op / n) if n else 0, "u1m_share": half(100 * u1m / n) if n else 0,
        "norm_n": sum(city[p][0] for p in prev) / len(prev) if prev else None,
        "norm_aed": sum(city[p][1] for p in prev) / len(prev) if prev else None,
        "months": (day - first).days // 30, "thin": n < WORKING_DAY, "city_n": {d: r[0] for d, r in city.items()},
    }


def _area_rows(ctx: dict) -> list[dict]:
    k = len(ctx["prev"])
    rows = ctx["con"].execute("""
        WITH day AS (SELECT * FROM _ds_sx WHERE d = $1),
        a AS (SELECT place, count(*) n, count(*) FILTER (WHERE reg = 'Off-Plan') op,
                     count(*) FILTER (WHERE v < 1e6) u1m, sum(v) aed,
                     median(v / (sqm * $3)) FILTER (WHERE sub IN ('Flat', 'Villa') AND sqm > 10) ppsf,
                     count(*) FILTER (WHERE sub IN ('Flat', 'Villa') AND sqm > 10) ppsf_n
              FROM day GROUP BY 1),
        bulk AS (SELECT place, max(c) k FROM (
                   SELECT place, round(v / sqm, -2), count(*) c FROM day WHERE reg = 'Ready' AND sqm > 0 GROUP BY 1, 2
                   UNION ALL SELECT place, v, count(*) FROM day WHERE reg = 'Ready' GROUP BY 1, 2)
                 GROUP BY 1),
        top AS (SELECT place, any_value(project) project, any_value(brand) brand, bool_or(reviewed) reviewed, count(*) c,
                       row_number() OVER (PARTITION BY place ORDER BY count(*) DESC, pkey) rk
                FROM day WHERE pkey IS NOT NULL GROUP BY place, pkey),
        nm AS (SELECT place, count(*) / $4 AS normal FROM _ds_sx WHERE list_contains($2::DATE[], d) GROUP BY 1),
        hist AS (SELECT place, max(c) prev_max FROM (SELECT place, d, count(*) c FROM _ds_sx WHERE d < $1 GROUP BY 1, 2)
                 GROUP BY 1),
        p30 AS (SELECT place, median(v / (sqm * $3)) ppsf30, count(*) n30 FROM _ds_sx
                WHERE d BETWEEN $1 - 30 AND $1 - 1 AND sub IN ('Flat', 'Villa') AND sqm > 10 GROUP BY 1)
        SELECT a.place, a.n, a.op, a.u1m, a.aed, a.ppsf, a.ppsf_n, coalesce(bulk.k, 0), top.project, top.brand,
               coalesce(top.reviewed, false), coalesce(top.c, 0), coalesce(nm.normal, 0), coalesce(hist.prev_max, 0),
               p30.ppsf30, coalesce(p30.n30, 0)
        FROM a LEFT JOIN bulk USING (place) LEFT JOIN top ON top.place = a.place AND top.rk = 1
             LEFT JOIN nm USING (place) LEFT JOIN hist USING (place) LEFT JOIN p30 USING (place)
        WHERE a.n >= $5 ORDER BY a.n DESC, a.place""",
        [ctx["day"], ctx["prev"], dld.SQFT, max(k, 1), AREA_MIN]).fetchall()
    out = []
    for (pl, n, op, u1m, value, ppsf, ppsf_n, bulk, project, brand, reviewed, top_c, normal, prev_max,
         ppsf30, n30) in rows:
        out.append({
            "place": pl, "n": n, "op": op, "op_share": half(100 * op / n), "u1m": u1m, "u1m_share": half(100 * u1m / n),
            "aed": value, "ppsf": ppsf, "ppsf_n": ppsf_n, "ppsf30": ppsf30, "n30": n30,
            "bulk": bulk >= BULK_MIN and bulk >= BULK_SHARE * n, "cluster": bulk if bulk >= BULK_MIN else 0,
            "project": proj_name(project) if project else None, "dev": dld.brand_name(brand) if reviewed else None,
            "top_c": top_c, "top_share": top_c / n,
            "normal": normal if k else None, "ratio": n / normal if k and normal else None,
            "record": n > prev_max and ctx["months"] >= 2,
        })
    return out


# ---------- daily stories ----------

def _when(ctx: dict) -> str:
    return f"the previous four {ctx['wd']}s" if len(ctx["prev"]) == 4 else f"recent {ctx['wd']}s"


def _usual(ctx: dict, normal: float) -> str:
    """'an average of 20 on the previous four Mondays', to follow 'against'."""
    return f"fewer than one a day on {_when(ctx)}" if normal < 0.5 else f"an average of {num(normal)} on {_when(ctx)}"


def _surge(ctx: dict, a: dict, per_dev: dict, projects: set) -> dict | None:
    wd, day, pl, n = ctx["wd"], ctx["day"], a["place"], a["n"]
    ratio, normal = a["ratio"], a["normal"]
    big = ratio is None  # no sales at all on the normal days
    vs = "new" if big else f"{num(ratio, 1 if ratio < 9.95 else 0)}x" if ratio >= 2 else signed(100 * (ratio - 1))
    vs_fig = fig(vs, [f"vs a normal {wd}", "vs normal"]) if not big and normal >= 2 else \
        fig(num(normal) if normal >= 0.5 else "<1", [f"Usual {wd} deals", "Usual deals"])
    strength = 6 if big else math.log2(ratio)
    score = 38 + min(30, 14 * strength) + min(14, n / 8) + (8 if a["record"] else 0)
    photo = {"area": pl}
    if a["top_share"] >= ONE_PROJECT and a["project"]:
        p, dev, c = a["project"], a["dev"], a["top_c"]
        if per_dev.get(dev or p, 0) >= 2:  # at most two project stories per developer a day
            return None
        per_dev[dev or p] = per_dev.get(dev or p, 0) + 1
        projects.add(p)
        fact = f"{c} of the {n} sales in {pl} on {wd} were in {with_dev(p, dev)}."
        return story(
            "surge", f"{p} {pl}", day,
            [f"{p} drives a busy {wd} in {pl}", f"{p} drives a busy day in {pl}", f"{p} lifts {pl} sales"],
            [f"{fact} The whole area averaged {'fewer than one sale' if normal < 0.5 else num(normal) + ' sales'} "
             f"on {_when(ctx)}.", fact],
            [fig(str(c), [f"Deals in {p}", "Deals in the project"]), fig(str(n), [f"Deals in {pl}", "Deals in the area"]),
             vs_fig],
            pl, [f"{n} DEALS · {half(100 * a['top_share'])}% IN ONE PROJECT", f"{n} DEALS · ONE PROJECT LEADS"],
            photo, score + 4, fact)
    if a["record"]:
        heads = [f"{pl} has its busiest day in {NUM_WORDS.get(ctx['months'], ctx['months'])} months",
                 f"{pl} has its busiest day in months"]
        fact = (f"{pl} recorded {n} sales on {wd}, more than on any day in the past {ctx['months']} months"
                + ("." if big else f" and {times(ratio)} a normal {wd}."))
    else:
        heads = ([f"{pl} sales run {num(100 * (ratio - 1))}% above a normal {wd}"] if ratio < 2 else
                 [f"{pl} sales reach {times(ratio)} a normal {wd}", f"{pl} sales reach {times(ratio)} normal"])
        fact = f"{pl} recorded {n} sales on {wd}, against {_usual(ctx, normal)}."
    extra = f" {a['op_share']}% were off-plan."
    if a["project"] and a["top_c"] >= 3:
        extra += f" {a['project']} was the busiest project, with {a['top_c']}."
    return story("surge", pl, day, heads, [fact + extra, fact + f" {a['op_share']}% were off-plan.", fact],
                 [fig(str(n), [f"Deals on {wd}", "Deals"]), vs_fig, fig(f"{a['op_share']}%", "Off-plan share")],
                 pl, f"{n} DEALS · {a['op_share']}% OFF-PLAN", photo, score, fact)


def _angles(ctx: dict, a: dict) -> list[tuple[float, str]]:
    out = []
    s = a["op_share"]
    if s >= 80 or s <= 25:
        out.append((abs(s - 55) / 45, "offplan"))
    if a["u1m_share"] >= 60:
        out.append(((a["u1m_share"] - 50) / 50, "under1m"))
    r = a["ratio"]
    if r and a["normal"] >= 10 and (1.25 <= r < SURGE_RATIO or r <= 0.7):
        out.append((min(1.0, abs(r - 1) * 1.5), "normal"))
    if a["ppsf"] and a["ppsf_n"] >= 10 and a["ppsf30"] and a["n30"] >= 50:
        out.append((0.2 + min(0.5, abs(a["ppsf"] / a["ppsf30"] - 1)), "ppsf"))
    return sorted(out, reverse=True)


def _spotlight(ctx: dict, a: dict, angle: str, strength: float) -> dict | None:
    wd, day, pl, n = ctx["wd"], ctx["day"], a["place"], a["n"]
    lead_proj = (f" {a['project']} accounted for {a['top_c']}." if a["project"] and a["top_share"] >= 0.3 else "")
    deals = fig(str(n), [f"Deals on {wd}", "Deals"])
    usual = a["ratio"] is not None and a["ratio"] < SURGE_RATIO and not a["record"]
    score = 22 + 18 * strength + min(10, n / 8) - (10 if pl == "JVC" and usual else 0)
    sub = f"{n} DEALS · {a['op_share']}% OFF-PLAN"
    if angle == "offplan":
        s = a["op_share"]
        heads = ([f"Off-plan makes up {s}% of {pl} sales on {wd}", f"Off-plan makes up {s}% of {pl} sales"] if s >= 50 else
                 [f"Ready property makes up {100 - s}% of {pl} sales on {wd}", f"Ready property leads {pl} sales"])
        fact = f"{a['op']} of the {n} sales in {pl} on {wd} were off-plan, against {ctx['op_share']}% across Dubai."
        figs = [deals, fig(f"{s}%", "Off-plan share"), fig(f"{ctx['op_share']}%", "City off-plan share")]
    elif angle == "under1m":
        u = a["u1m_share"]
        heads = [f"{u}% of {pl} sales on {wd} were under AED 1 million", f"{u}% of {pl} sales came in under AED 1M"]
        fact = f"{a['u1m']} of the {n} sales in {pl} on {wd} were below AED 1 million, against {ctx['u1m_share']}% across Dubai."
        figs = [deals, fig(f"{u}%", "Under AED 1M"), fig(f"{ctx['u1m_share']}%", "City, under AED 1M")]
    elif angle == "normal":
        r = a["ratio"]
        heads = ([f"{pl} runs {num(100 * (r - 1))}% above a normal {wd}"] if r > 1 else
                 [f"{pl} sales run {num(100 * (1 - r))}% below a normal {wd}", f"{pl} has a quiet {wd}"])
        fact = f"{pl} recorded {n} sales on {wd}, against {_usual(ctx, a['normal'])}."
        figs = [deals, fig(num(a["normal"]), [f"Usual {wd} deals", "Usual deals"]),
                fig(signed(100 * (r - 1)), [f"vs a normal {wd}", "vs normal"])]
        lead_proj = f" {a['op_share']}% were off-plan." + lead_proj
    else:
        p, p30 = half(a["ppsf"]), half(a["ppsf30"])
        heads = [f"Typical {pl} price: AED {p:,} per sq ft on {wd}", f"Typical {pl} price: AED {p:,} per sq ft"]
        fact = (f"The median flat or villa sold in {pl} on {wd} went for AED {p:,} per sq ft, across {a['ppsf_n']} deals, "
                f"against AED {p30:,} over the previous 30 days.")
        figs = [fig(f"{p:,}", "AED per sq ft, median"), fig(f"{p30:,}", "30-day median"),
                fig(str(a["ppsf_n"]), "Flat and villa deals")]
        sub = f"{n} DEALS · AED {p:,}/SQ FT"
    return story("area", pl, day, heads, [fact + lead_proj, fact], figs, pl, sub, {"area": pl}, score, fact)


def _developers(ctx: dict, projects: set) -> list[dict]:
    con, day, wd = ctx["con"], ctx["day"], ctx["wd"]
    rows = con.execute("""
        SELECT brand, bool_or(reviewed), d, count(*), sum(v) FROM _ds_sx
        WHERE brand IS NOT NULL AND d BETWEEN $1 - 30 AND $1 GROUP BY brand, d""", [day]).fetchall()
    devs: dict[str, dict] = {}
    for raw, reviewed, d, n, value in rows:
        m = devs.setdefault(dld.brand_name(raw), {"raw": set(), "reviewed": False, "days": {}})
        m["raw"].add(raw)
        m["reviewed"] |= bool(reviewed)
        acc = m["days"].setdefault(d, [0, 0.0])
        acc[0] += n
        acc[1] += value
    out = []
    for name, m in devs.items():
        n, value = m["days"].get(day, (0, 0.0))
        before = [v[1] for d, v in m["days"].items() if d < day]
        if not m["reviewed"] or value < DEV_MIN_AED or n < DEV_MIN_DEALS or not before or value <= max(before):
            continue
        best = max(before)
        top = con.execute("""
            SELECT any_value(project), any_value(place), count(*) c FROM _ds_sx
            WHERE d = ? AND list_contains(?::VARCHAR[], brand) GROUP BY pkey ORDER BY c DESC, 1 LIMIT 2""",
                          [day, sorted(m["raw"])]).fetchall()
        fact = f"DLD recorded {n} sales worth {aed(value)} in {name} projects on {wd}, the most by value in 30 days."
        score = 40 + min(25, value / 20e6) + min(8, 4 * (value / best - 1)) + 5
        leads = top[0][2] >= 0.2 * n and (len(top) == 1 or top[0][2] > top[1][2])
        if leads:
            p, pl, c = proj_name(top[0][0]), top[0][1], top[0][2]
            projects.add(p)
            title, sub, photo, dek = p, [f"{name.upper()} · {pl.upper()}", name.upper()], {"area": pl}, \
                [f"{fact} {p} in {pl} led with {c}.", fact]
        else:  # no project stands out: the story is the developer's, citywide
            title, sub, photo, dek = "Dubai", f"{name.upper()} · {n} DEALS", {"topic": "skyline"}, fact
        out.append(story(
            "developer", name, day,
            [f"Sales in {name} projects hit a 30-day high of {aed(value)}", f"{name} projects have their best day in a month"],
            dek, [fig(aed(value, True), "Sales value"), fig(str(n), "Deals"), fig(aed(best, True), "Previous 30-day best")],
            title, sub, photo, score, fact))
    return [s for s in out if s]


def _citywide_day(ctx: dict) -> dict | None:
    if not ctx["norm_n"] or ctx["thin"]:
        return None
    ch = 100 * (ctx["n"] / ctx["norm_n"] - 1)
    if abs(ch) < 25:
        return None
    wd = ctx["wd"]
    fact = (f"DLD recorded {ctx['n']:,} sales worth {aed(ctx['aed'])} on {wd}, against {_usual(ctx, ctx['norm_n'])}.")
    head = f"Dubai property sales run {num(abs(ch))}% {'above' if ch > 0 else 'below'} a normal {wd}"
    return story("citywide", "dubai-day", ctx["day"], head, [f"{fact} {ctx['op_share']}% were off-plan.", fact],
                 [fig(f"{ctx['n']:,}", [f"Deals on {wd}", "Deals"]), fig(signed(ch), [f"vs a normal {wd}", "vs normal"]),
                  fig(aed(ctx["aed"], True), "Sales value")],
                 "Dubai", f"{ctx['n']:,} DEALS · {ctx['op_share']}% OFF-PLAN", {"topic": "skyline"},
                 34 + min(30, abs(ch) / 2), fact)


# ---------- weekly stories ----------

def _base(w: dict) -> str:
    return f"the week to {short_date(w['base_end'])}"


def _citywide_week(ctx: dict, w: dict) -> dict | None:
    rng = [w["start"], w["end"], w["base_start"], w["base_end"]]
    t = {r[0]: r[1:] for r in ctx["con"].execute("""
        SELECT d >= $1, count(*), count(*) FILTER (WHERE reg = 'Off-Plan'), sum(v),
               median(v / sqm) FILTER (WHERE sub IN ('Flat', 'Villa') AND sqm > 10)
        FROM tx WHERE grp = 'Sales' AND (d BETWEEN $1 AND $2 OR d BETWEEN $3 AND $4) GROUP BY 1""", rng).fetchall()}
    if True not in t or False not in t:
        return None
    (n, op, value, ppsm), (n0, op0, value0, ppsm0) = t[True], t[False]
    s, s0 = half(100 * op / n), half(100 * op0 / n0)
    vch, pch = 100 * (value / value0 - 1), 100 * (ppsm / ppsm0 - 1)
    end, base = short_date(w["end"]), _base(w)
    ppsf, ppsf0 = half(ppsm / dld.SQFT), half(ppsm0 / dld.SQFT)
    options = []
    if abs(vch) >= 10:
        fact = f"Dubai property sales totalled {aed(value)} across {n:,} deals in the week to {end}, against {aed(value0)} in {base}."
        options.append((abs(vch) / 10, story(
            "citywide", "sales-value", w["end"],
            f"Dubai sales value {'rises' if vch > 0 else 'falls'} {num(abs(vch))}% last week, to {aed(value)}",
            [f"{fact} Off-plan made up {s}% of deals.", fact],
            [fig(aed(value, True), "Sales value last week"), fig(signed(vch), [f"vs week to {short_date(w['base_end'])}", "vs base week"]),
             fig(f"{n:,}", "Deals last week")],
            "Dubai", f"{n:,} DEALS · {aed(value, True)}", {"topic": "skyline"}, 30 + min(25, abs(vch)), fact)))
    if abs(s - s0) >= 4:
        fact = f"Off-plan made up {s}% of the {n:,} Dubai sales in the week to {end}, against {s0}% in {base}."
        options.append((abs(s - s0) / 4, story(
            "citywide", "off-plan-share", w["end"],
            f"Off-plan share {'rises' if s > s0 else 'falls'} to {s}% of Dubai sales last week",
            [f"{fact} Sales value was {aed(value)}.", fact],
            [fig(f"{s}%", "Off-plan share"), fig(f"{s0}%", [f"Week to {short_date(w['base_end'])}", "Base week"]),
             fig(f"{op:,}", "Off-plan deals")],
            "Dubai", f"{op:,} OFF-PLAN DEALS", {"topic": "skyline"}, 30 + min(20, 2 * abs(s - s0)), fact)))
    if abs(pch) >= 4:
        fact = (f"The median flat or villa sold in Dubai in the week to {end} went for AED {ppsf:,} per sq ft, "
                f"against AED {ppsf0:,} in {base}.")
        options.append((abs(pch) / 4, story(
            "citywide", "price-per-sq-ft", w["end"],
            f"Typical Dubai price per sq ft {'rises' if pch > 0 else 'eases'} {num(abs(pch))}% last week",
            fact, [fig(f"{ppsf:,}", "AED per sq ft, median"), fig(f"{ppsf0:,}", [f"Week to {short_date(w['base_end'])}", "Base week"]),
                   fig(signed(pch), "Change")],
            "Dubai", f"AED {ppsf:,} PER SQ FT", {"topic": "skyline"}, 28 + min(20, 2 * abs(pch)), fact)))
    options = [o for o in options if o[1]]
    return max(options, key=lambda o: o[0])[1] if options else None


def _movers(ctx: dict, w: dict, daily_projects: set, per_dev: dict) -> list[dict]:
    rows = ctx["con"].execute("""
        WITH s AS (SELECT place, reg, d >= $1 AS cur, pkey, project, brand, reviewed, v, sqm FROM _ds_sx
                   WHERE d BETWEEN $1 AND $2 OR d BETWEEN $3 AND $4),
        seg AS (SELECT place, reg, count(*) FILTER (WHERE cur) c, count(*) FILTER (WHERE NOT cur) p FROM s
                GROUP BY 1, 2 HAVING c >= $5 AND p >= $5),
        tp AS (SELECT place, reg, cur, any_value(project) project, any_value(brand) brand, bool_or(reviewed) reviewed,
                      count(*) k, row_number() OVER (PARTITION BY place, reg, cur ORDER BY count(*) DESC, pkey) rk
               FROM s WHERE pkey IS NOT NULL GROUP BY place, reg, cur, pkey),
        bk AS (SELECT place, reg, cur, max(k) k FROM (
                 SELECT place, reg, cur, round(v / sqm, -2), count(*) k FROM s WHERE reg = 'Ready' AND sqm > 0 GROUP BY ALL
                 UNION ALL SELECT place, reg, cur, v, count(*) FROM s WHERE reg = 'Ready' GROUP BY ALL)
               GROUP BY ALL)
        SELECT seg.place, seg.reg, seg.c, seg.p, a.project, a.brand, coalesce(a.reviewed, false), coalesce(a.k, 0),
               b.project, coalesce(b.k, 0), coalesce(x.k, 0), coalesce(y.k, 0)
        FROM seg
        LEFT JOIN tp a ON a.place = seg.place AND a.reg = seg.reg AND a.cur AND a.rk = 1
        LEFT JOIN tp b ON b.place = seg.place AND b.reg = seg.reg AND NOT b.cur AND b.rk = 1
        LEFT JOIN bk x ON x.place = seg.place AND x.reg = seg.reg AND x.cur
        LEFT JOIN bk y ON y.place = seg.place AND y.reg = seg.reg AND NOT y.cur""",
        [w["start"], w["end"], w["base_start"], w["base_end"], MOVER_MIN]).fetchall()
    end, base, bend = short_date(w["end"]), _base(w), short_date(w["base_end"])
    picks = []
    for pl, reg, c, p, proj_c, brand, reviewed, k_c, proj_p, k_p, bulk_c, bulk_p in rows:
        ch = 100 * (c / p - 1)
        if abs(ch) < MOVER_CHANGE or (bulk_c >= BULK_MIN and bulk_c >= BULK_SHARE * c) or \
                (bulk_p >= BULK_MIN and bulk_p >= BULK_SHARE * p):
            continue
        seg = "Off-plan" if reg == "Off-Plan" else "Ready"
        fact = f"{seg} sales in {pl} {'rose' if ch > 0 else 'fell'} to {c} in the week to {end}, from {p} in {base}."
        heads = ([f"{seg} sales in {pl} {'up' if ch > 0 else 'down'} {num(abs(ch))}% last week"] if ch < 100 else
                 [f"{seg} sales in {pl} rise to {c} last week, from {p}"])
        extra = ""
        key_proj = dev = None
        if ch > 0 and proj_c and k_c >= ONE_PROJECT * c:
            key_proj = proj_name(proj_c)
            dev = dld.brand_name(brand) if reviewed else None
            heads.insert(0, f"{key_proj} lifts {seg.lower()} sales in {pl} " +
                         (f"{num(ch)}% last week" if ch < 100 else f"to {c} last week"))
            extra = f" {with_dev(key_proj, dev)} accounted for {k_c} of them."
        elif ch < 0 and proj_p and k_p >= ONE_PROJECT * p:
            key_proj = proj_name(proj_p)
            extra = f" {key_proj} had {k_p} of the sales in {base}."
        if key_proj and key_proj in daily_projects:
            continue  # the daily stories already tell this one
        score = 28 + min(25, abs(ch) / 6) + min(10, max(c, p) / 25)
        picks.append((dev or key_proj, story(
            "mover", f"{pl} {seg}", w["end"], heads, [fact + extra, fact],
            [fig(str(c), f"{seg}, last week"), fig(str(p), [f"Week to {bend}", "Base week"]), fig(signed(ch), "Change")],
            pl, f"{seg.upper()} · {c} DEALS · {signed(ch)}", {"area": pl}, score, fact)))
    out, seen = [], set()
    for owner, s in sorted((p for p in picks if p[1]), key=lambda p: -p[1]["score"]):
        if s["place_title"] in seen or len(out) == 3 or (owner and per_dev.get(owner, 0) >= 2):
            continue
        seen.add(s["place_title"])
        if owner:
            per_dev[owner] = per_dev.get(owner, 0) + 1
        out.append(s)
    return out


def _rents(ctx: dict, w: dict) -> list[dict]:
    con = ctx["con"]
    lines = dld.rent_lines(con, w)  # also builds the temp table `rent` for both weeks
    rng = [w["start"], w["end"], w["base_start"], w["base_end"]]
    end, base, bend = short_date(w["end"]), _base(w), short_date(w["base_end"])
    counts: dict[str, list[int]] = {}
    for area, c_now, c_prev in con.execute("""
            WITH x AS (SELECT area, beds, d >= $1 AS cur, count(*) c FROM rent
                       WHERE amount BETWEEN 10000 AND 5000000 AND (d BETWEEN $1 AND $2 OR d BETWEEN $3 AND $4) GROUP BY 1, 2, 3)
            SELECT a.area, a.c, b.c FROM x a JOIN x b ON a.area = b.area AND a.beds = b.beds AND a.cur AND NOT b.cur
            WHERE a.c >= 5 AND b.c >= 5""", rng).fetchall():
        acc = counts.setdefault(dld.area_name(area).upper(), [0, 0])
        acc[0] += c_now
        acc[1] += c_prev
    by_label = {}
    for name in {dld.area_name(r[0]) for r in con.execute("SELECT DISTINCT area FROM rent").fetchall()}:
        by_label.setdefault(name.upper(), name)
    totals = dict(con.execute("""
        SELECT d >= $1, count(*) FROM rent WHERE d BETWEEN $1 AND $2 OR d BETWEEN $3 AND $4 GROUP BY 1""", rng).fetchall())
    if not totals.get(True) or not totals.get(False) or not 0.75 <= totals[True] / totals[False] <= 1.33:
        return []  # lease counts moved by a third or more: a holiday or a break in the Ejari feed, not a market move
    out = []
    for line in lines:
        if not line["label"].startswith("RENTS · "):
            continue
        key = line["label"][len("RENTS · "):]
        ch, (c_now, c_prev) = line["change"], counts.get(key, (0, 0))
        pl = by_label.get(key, key.title())
        if abs(ch) < RENT_CHANGE or c_now < RENT_MIN or c_prev < RENT_MIN:
            continue
        fact = (f"Comparing like-for-like homes, median Ejari rents in {pl} were {num(abs(ch), 1)}% "
                f"{'higher' if ch > 0 else 'lower'} in the week to {end} than in {base}, across {c_now:,} leases.")
        out.append(story(
            "rents", pl, w["end"],
            [f"{pl} rents {'rise' if ch > 0 else 'ease'} {num(abs(ch), 1)}% last week on like-for-like leases",
             f"{pl} rents {'rise' if ch > 0 else 'ease'} {num(abs(ch), 1)}% last week"],
            fact, [fig(("+" if ch > 0 else "-") + num(abs(ch), 1) + "%", "Rent, like for like"), fig(f"{c_now:,}", "Leases last week"),
                   fig(f"{c_prev:,}", [f"Week to {bend}", "Leases, base week"])],
            pl, f"{c_now:,} LEASES · {'+' if ch > 0 else '-'}{num(abs(ch), 1)}%", {"area": pl}, 28 + min(14, 2 * abs(ch)) + min(12, c_now / 60), fact))
    out = sorted((s for s in out if s), key=lambda s: -s["score"])[:2]
    t = {r[0]: r[1:] for r in con.execute("""
        SELECT d >= $1, count(*) FILTER (WHERE version = 'New'), count(*) FILTER (WHERE version = 'Renewed')
        FROM rent WHERE d BETWEEN $1 AND $2 OR d BETWEEN $3 AND $4 GROUP BY 1""", rng).fetchall()}
    if True in t and False in t and all(t[True]) and all(t[False]):
        (new, ren), (new0, ren0) = t[True], t[False]
        nch, rch = 100 * (new / new0 - 1), 100 * (ren / ren0 - 1)
        if max(abs(nch), abs(rch)) >= 10:
            fact = (f"Ejari recorded {new:,} new residential leases and {ren:,} renewals in the week to {end}, "
                    f"against {new0:,} and {ren0:,} in {base}.")
            heads = [f"New leases {'rise' if nch > 0 else 'fall'} {num(abs(nch))}% last week as renewals "
                     f"{'rise' if rch > 0 else 'fall'} {num(abs(rch))}%",
                     f"New leases {'rise' if nch > 0 else 'fall'} {num(abs(nch))}% last week"]
            s = story("rents", "new-leases", w["end"], heads, fact,
                      [fig(f"{new:,}", "New leases last week"), fig(f"{ren:,}", "Renewals last week"),
                       fig(f"{half(100 * new / (new + ren))}%", "Share that were new")],
                      "Dubai", f"{new + ren:,} LEASES · {signed(nch)} NEW", {"topic": "skyline"},
                      28 + min(20, max(abs(nch), abs(rch)) / 2), fact)
            if s:
                out.append(s)
    return out


# ---------- projects ----------

def _projects(ctx: dict) -> list[dict]:
    con, day = ctx["con"], ctx["day"]
    out = []
    for name, dev, community, area_dld, units, handover, seen in con.execute("""
            SELECT project_name, developer_brand, community, area_name_dld, units_est, handover_est, first_seen
            FROM announced.announced_projects
            WHERE status = 'registered' AND first_seen BETWEEN ?::DATE - 6 AND ?::DATE AND units_est > 0
              AND handover_est IS NOT NULL
            ORDER BY units_est DESC, project_name LIMIT 2""", [day, day]).fetchall():
        p, d = proj_name(name), dev_name(dev)
        comm = place(community) if community else place(area_dld)
        try:
            hand = dt.date.fromisoformat(handover[:7] + "-01").strftime("%b %Y")
        except ValueError:
            continue
        fact = f"{with_dev(p, d)}, with {units:,} planned units in {comm}, joined the DLD project register on {short_date(seen)}."
        out.append(story(
            "project", p, seen,
            [f"New project: {with_dev(p, d)} in {comm}", f"New project: {with_dev(p, d)}", f"New project: {p}"],
            [f"{fact} Handover is due in {hand}.", fact],
            [fig(f"{units:,}", "Planned units"), fig(hand, "Expected handover"), fig(short_date(seen), "Registered with DLD")],
            p, [comm.upper(), place(area_dld).upper()], {"area": place(area_dld or community)},
            34 + min(12, units / 60) + 5, fact))
    soon = con.execute("""
        SELECT l.project_name, l.developer, l.launch_date, l.planned_units, a.community, a.area_name_dld, l.sales_n
        FROM announced.launch_truth l LEFT JOIN announced.announced_projects a USING (project_key)
        WHERE l.status = 'coming_soon' AND l.launch_date BETWEEN ?::DATE + 1 AND ?::DATE + 21 AND l.planned_units >= 150
        ORDER BY l.planned_units DESC, l.launch_date""", [day, day]).fetchall()
    for name, dev, when, units, community, area_dld, sales_n in soon:
        if sales_n:
            continue
        sold = con.execute("""
            SELECT count(*) FROM tx WHERE d <= $2 AND (upper(trim(project)) LIKE upper(trim($1)) || '%'
                                                     OR upper(trim($1)) LIKE upper(trim(project)) || '%')""",
                           [name, day]).fetchone()[0]
        if sold:
            continue  # it is already selling, so not "coming"
        p, d = proj_name(name), dev_name(dev)
        comm = place(community) if community else (place(area_dld) if area_dld else None)
        where = f" in {comm}" if comm else ""
        fact = (f"The DLD project register lists {short_date(when)} {when.year} as the start date for {with_dev(p, d)}{where}, "
                f"with {units:,} planned units.")
        out.append(story(
            "project", p, day,
            [f"DLD register lists a {short_date(when)} start for {with_dev(p, d)}{where}",
             f"DLD register lists a {short_date(when)} start for {with_dev(p, d)}",
             f"DLD register lists a {short_date(when)} start for {p}"],
            [f"{fact} No sales were recorded up to {ctx['wd']}.", fact],
            [fig(f"{units:,}", "Planned units"), fig(short_date(when), "Register start date"), fig("0", "Sales recorded so far")],
            p, [f"{comm.upper()} · {units:,} UNITS" if comm else f"{units:,} UNITS", f"{units:,} UNITS"],
            {"area": place(area_dld)} if area_dld else {"topic": "skyline"}, 26 + min(8, units / 100), fact))
        break
    return [s for s in out if s]


# ---------- the pool ----------

def candidates(con=None, day: dt.date | str | None = None) -> list[dict]:
    """Distinct, checked story candidates for `day` (default: the latest complete DLD day), best first."""
    con = con or dld.connect()
    _prepare(con)
    if day is None:
        day, _ = dld.latest_complete_day(con)
    elif isinstance(day, str):
        day = dt.date.fromisoformat(day)
    ctx = _context(con, day)

    # Daily: surges (area or project-driven), then spotlights on other busy areas, developers, the city.
    areas = [] if ctx["thin"] else [a for a in _area_rows(ctx) if not a["bulk"]]
    per_dev: dict[str, int] = {}
    projects: set[str] = set()
    surges, surged = [], set()
    for a in areas:
        if a["ratio"] is None and a["normal"] is None:
            continue
        n_eff = a["n"] - a["cluster"]  # without any block of same-price ready deals
        if (a["ratio"] is None or n_eff >= SURGE_RATIO * a["normal"]) and n_eff - (a["normal"] or 0) >= SURGE_EXTRA:
            surged.add(a["place"])
            s = _surge(ctx, a, per_dev, projects)
            if s:
                surges.append(s)
    spots, angles_used = [], set()
    # One project with half an area's deals is that project's story, not the area's.
    for a in [a for a in areas if a["place"] not in surged and a["top_share"] < ONE_PROJECT][:6]:
        if len(spots) == 3:
            break
        for strength, angle in _angles(ctx, a):
            if angle not in angles_used:
                s = _spotlight(ctx, a, angle, strength)
                if s:
                    spots.append(s)
                    angles_used.add(angle)
                    break
    daily = surges + spots + _developers(ctx, projects)
    city_day = _citywide_day(ctx)
    if city_day:
        daily.append(city_day)

    # Weekly and register stories.
    w = dld.compare_weeks(con, day)
    weekly = _projects(ctx)
    working = [sum(ctx["city_n"].get(s + dt.timedelta(days=i), 0) >= WORKING_DAY for i in range(7))
               for s in (w["start"], w["base_start"])]
    if working[0] == working[1]:  # a holiday week against a full one is not a market move
        city_week = _citywide_week(ctx, w)
        weekly += _movers(ctx, w, projects, per_dev) + _rents(ctx, w) + ([city_week] if city_week else [])

    # The lead: the day's strongest story; on a quiet day (nothing daily scores 40+), the strongest overall.
    pool = daily + weekly
    if pool and not ctx["thin"]:
        best_daily = max(daily, key=lambda s: s["score"], default=None)
        best = best_daily if best_daily and best_daily["score"] >= 40 else max(pool, key=lambda s: s["score"])
        pool.remove(best)
        wd, op, n, value = ctx["wd"], ctx["op_share"], ctx["n"], aed(ctx["aed"])
        if best is city_day:
            city = [f"{op}% of them were off-plan."]
        elif best in daily:
            city = [f"Citywide, DLD recorded {n:,} sales worth {value} on {wd}, {op}% of them off-plan.",
                    f"Citywide: {n:,} sales worth {value}, {op}% off-plan.", f"Citywide: {n:,} sales, {op}% off-plan."]
        else:
            city = [f"On {wd}, DLD recorded {n:,} sales worth {value} across Dubai, {op}% of them off-plan.",
                    f"On {wd}, Dubai recorded {n:,} sales worth {value}.", f"On {wd}, Dubai recorded {n:,} sales."]
        lead = dict(best, kind="lead", id="lead-" + best["id"].split("-", 1)[1], score=min(100, best["score"] + 8))
        lead["dek"] = fit([f"{best['dek']} {c}" for c in city] + [f"{best['_fact']} {c}" for c in city], 200) or best["dek"]
        pool.insert(0, lead)

    pool = sorted(pool, key=lambda s: (s["kind"] != "lead", -s["score"]))[:MAX_STORIES]
    seen: set[str] = set()
    for s in pool:
        s.pop("_fact", None)
        while s["id"] in seen:
            s["id"] += "-2"
        seen.add(s["id"])
    return pool


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    connection = dld.connect()
    for arg in sys.argv[1:] or [None]:
        pool = candidates(connection, arg)
        print(f"\n=== {arg or 'latest'}: {len(pool)} candidates ===")
        for s in pool:
            print(f"[{s['score']:>3}] {s['kind']:<9} {s['id']}")
            print(f"      {s['headline']}  ({len(s['headline'])})")
            print(f"      {s['dek']}  ({len(s['dek'])})")
            print("      " + " | ".join(f"{f['value']} = {f['label']}" for f in s["figs"]))
            print(f"      {s['place_title']} / {s['place_sub']} / {s['photo_hint']}")
