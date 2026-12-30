"""The newest DLD registrations, straight from the DLD open-data gateway: public/data/deals.json.

Feeds the NEW DEALS bar, and brings the AED SOLD, SALES and OFF-PLAN cards up to yesterday when the warehouse is behind.

Runs five times a day on the Google Cloud machine (ops/google), which the gateway answers; it is not part of the GitHub refresh. Everything
still works without this file or with an old one: the cards fall back to the warehouse days in wall.json, and the bar says how old it is.

The gateway files a deal under a DLD working day that ends at about 15:15; later deals go under the next working day, and weekend
deals under Monday. So the request looks a few days ahead, and days are counted here by the time on the deal itself.

No names of buyers, sellers or brokers are in the source, and none are written.

The same file carries the newest Sharjah sales, from pipeline/sharjah.py.

    python pipeline/live_deals.py                       # writes public/data/deals.json
    python pipeline/live_deals.py --sharjah             # only renews the Sharjah part of it
"""
from __future__ import annotations

import argparse
import collections
import datetime as dt
import json
import sys
import time
from pathlib import Path

import requests

sys.path.insert(0, str(Path(__file__).resolve().parent))
import sharjah  # noqa: E402
from common import OUT, iso, nice_case, now_dubai  # noqa: E402
from dld import SQFT, area_name  # noqa: E402

URL = "https://gateway.dubailand.gov.ae/open-data/transactions"
HEADERS = {"User-Agent": "market-wall/1.0 (python-requests; DLD open-data reader)", "Content-Type": "application/json"}
FILE = OUT / "deals.json"
DAYS_BACK = 9            # asked for, back from today; the first comes back cut short, so eight full days come out
CAP = 14000              # the gateway reports at most this many rows, so a total this big would be a cut one
BAR = 45                 # lines in the bar; the same home type in the same project shares a line
SALES, OTHERS, OLDER = 30, 8, 20      # of those: the biggest new sales (one pop-up each, about every four minutes), the biggest new
                                      # mortgages and gifts, and the latest from before, so the bar is never empty after a check
SMALL = 100_000          # AED: below this it is a part share or a correction, not a deal worth a line

WHAT = {"flat": "apartment", "villa": "villa", "office": "office", "shop": "shop", "show rooms": "showroom",
        "hotel apartment": "hotel apartment", "hotel rooms": "hotel room"}


def fetch(tries: int = 3) -> list[dict]:
    """Every registration of the last DAYS_BACK days, one row per transaction number."""
    today = now_dubai().date()
    us = lambda d: d.strftime("%m/%d/%Y")                                                # noqa: E731
    ask = {"P_FROM_DATE": us(today - dt.timedelta(days=DAYS_BACK)), "P_TO_DATE": us(today + dt.timedelta(days=5)), "P_GROUP_ID": "",
           "P_IS_OFFPLAN": "", "P_IS_FREE_HOLD": "", "P_AREA_ID": "", "P_USAGE_ID": "", "P_PROP_TYPE_ID": "",
           "P_TAKE": str(CAP), "P_SKIP": "0", "P_SORT": ""}
    err = None
    for k in range(tries):
        try:
            r = requests.post(URL, headers=HEADERS, json=ask, timeout=90)
            r.raise_for_status()
            rows = (r.json().get("response") or {}).get("result") or []
            total = rows[0]["TOTAL"] if rows else 0
            if not rows or total >= CAP or len(rows) < total:
                raise RuntimeError(f"incomplete answer: {len(rows)} of {total} rows")
            return list({(x["TRANSACTION_NUMBER"], x["GROUP_EN"]): x for x in reversed(rows)}.values())
        except (requests.RequestException, RuntimeError, ValueError, KeyError) as e:
            err = e
            if k + 1 < tries:
                time.sleep(10 * (k + 1))
    raise RuntimeError(f"the DLD gateway gave no usable answer: {err}")


def kind(x: dict) -> str | None:
    g = (x.get("GROUP_EN") or "").lower()
    if g == "sales":
        return "offplan" if x.get("IS_OFFPLAN_EN") == "Off-Plan" else "ready"
    return "mortgage" if g == "mortgage" else "gift" if g.startswith("gift") else None


def what(x: dict) -> str:
    """'2-bed apartment', 'villa', 'office', 'commercial land'."""
    sub = (x.get("PROP_SB_TYPE_EN") or "").strip()
    if (x.get("PROP_TYPE_EN") or "") == "Land":
        s = sub.lower()
        return "commercial land" if "commercial" in s else "residential land" if "resid" in s or "villa" in s or "housing" in s else "land"
    name = WHAT.get(sub.lower(), sub.lower() or "property")
    rooms = (x.get("ROOMS_EN") or "").strip()
    if name == "apartment" and rooms.lower() == "studio":
        return "studio"
    if name in ("apartment", "villa") and rooms.endswith("B/R") and rooms.split()[0].isdigit():
        return f"{rooms.split()[0]}-bed {name}"
    return "penthouse" if name == "apartment" and rooms.lower() == "penthouse" else name


def line(x: dict) -> dict:
    sqm, project = x.get("PROCEDURE_AREA") or 0, (x.get("PROJECT_EN") or "").strip()
    return {"at": x["INSTANCE_DATE"][:16], "kind": kind(x), "what": what(x), "area": " ".join(w[:1].upper() + w[1:] if w.lower() not in ("of", "the", "and") else w for w in area_name(x.get("AREA_EN")).split()),
            "project": (nice_case(project.upper()) if project.isupper() or project.islower() else project) or None,
            "aed": round(x["TRANS_VALUE"]), "sqft": round(sqm * SQFT) if sqm else None}


def lines(seen: list[dict], since: str | None = None) -> list[dict]:
    """The bar, newest first. A developer registers many near-identical homes at once, so those become one line with a count.
    Those new since the last check are counted on their own, and the biggest are kept: the page announces them."""
    out: dict[tuple, dict] = {}
    worth: collections.Counter = collections.Counter()
    for x in sorted(seen, key=lambda x: x["INSTANCE_DATE"], reverse=True):
        d = line(x)
        k = (d["at"][:10], d["kind"], d["what"], d["area"], d["project"], bool(since) and d["at"] > since)
        worth[k] += d["aed"]
        if k in out:
            out[k]["n"] += 1
            out[k]["aed"] = min(out[k]["aed"], d["aed"])                 # shown as "from AED ..."
        else:
            out[k] = {**d, "n": 1}
    if not since:
        return list(out.values())[:BAR]
    new = sorted((k for k in out if k[-1]), key=lambda k: -worth[k])
    keep = {*[k for k in new if k[1] in ("offplan", "ready")][:SALES], *[k for k in new if k[1] in ("mortgage", "gift")][:OTHERS],
            *[k for k in out if not k[-1]][:OLDER]}
    return [d for k, d in out.items() if k in keep]


def daily(rows: list[dict]) -> list[list]:
    """[day, off-plan sales, their AED, ready sales, their AED, mortgages, gifts], oldest first: the same shape as dld.days()."""
    out: dict[str, list] = {}
    for x in rows:
        k = kind(x)
        if not k:
            continue
        d = out.setdefault(x["INSTANCE_DATE"][:10], [0, 0.0, 0, 0.0, 0, 0])
        if k in ("offplan", "ready"):
            i = 0 if k == "offplan" else 2
            d[i] += 1
            d[i + 1] += x["TRANS_VALUE"] or 0
        else:
            d[4 if k == "mortgage" else 5] += 1
    return [[k, *(round(v) for v in out[k])] for k in sorted(out)]


def last_full_day(newest: str) -> str:
    """The latest day that can be shown as a day. A day still being filled in never is: the newest deal's own day counts only once
    that day is over, and then only if its deals run to the afternoon (evening ones arrive the next working morning)."""
    at, today = dt.datetime.fromisoformat(newest), now_dubai().date()
    done = at.date() if at.date() < today and at.hour >= 15 else at.date() - dt.timedelta(days=1)
    return str(done)


def before() -> str | None:
    """The newest deal of the last check. The page spaces out the deals after it until the next check."""
    try:
        return json.loads(FILE.read_text(encoding="utf-8"))["newest"]
    except (OSError, ValueError, KeyError):
        return None


def build(rows: list[dict], since: str | None = None) -> dict:
    now = now_dubai()
    newest = max(x["INSTANCE_DATE"] for x in rows)
    full = last_full_day(newest)
    first = str(now.date() - dt.timedelta(days=DAYS_BACK - 1))                   # the gateway cuts the first day asked for at 15:15
    days = daily(rows)
    seen = [x for x in rows if kind(x) and (x["TRANS_VALUE"] or 0) >= SMALL]
    homes = [x for x in seen if x["INSTANCE_DATE"][:10] == full and x["GROUP_EN"] == "Sales" and x.get("PROP_SB_TYPE_EN") in ("Flat", "Villa")]
    top = max(homes, key=lambda x: x["TRANS_VALUE"], default=None)
    day = next(d for d in days if d[0] == newest[:10])
    sold = [x for x in seen if x["INSTANCE_DATE"][:10] == day[0] and x["GROUP_EN"] == "Sales"]
    best = max(sold, key=lambda x: x["TRANS_VALUE"], default=None)
    return {"checked_at": iso(now), "newest": newest[:16], "since": since, "full_day": full, "source": "Dubai Land Department open data",
            "today": {"day": day[0], "sales": day[1] + day[3], "aed": day[2] + day[4], "mortgages": day[5], "gifts": day[6],
                      "best": line(best) if best else None},
            "days": [d for d in days if first <= d[0] <= full], "top": line(top) if top else None, "deals": lines(seen, since)}


def dump(snap: dict) -> str:
    return json.dumps(snap, ensure_ascii=False, separators=(",", ":"))


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--rows", help="read saved gateway rows instead of asking (for tests)")
    ap.add_argument("--sharjah", action="store_true", help="only renew the Sharjah part of the file")
    a = ap.parse_args()
    t0 = time.time()
    if a.sharjah:
        s = json.loads(FILE.read_text(encoding="utf-8")) | {"sharjah": sharjah.latest(FILE)}
        FILE.write_text(dump(s), encoding="utf-8")
        print(f"Sharjah renewed: up to {(s['sharjah'] or {}).get('newest')}")
        sys.exit()
    raw = fetch() if not a.rows else list({(x["TRANSACTION_NUMBER"], x["GROUP_EN"]): x for x in reversed(json.loads(Path(a.rows).read_text(encoding="utf-8")))}.values())
    s = build(raw, before()) | {"sharjah": sharjah.latest(FILE)}
    FILE.write_text(dump(s), encoding="utf-8")
    kinds = collections.Counter(d["kind"] for d in s["deals"])
    print(f"done in {time.time() - t0:.0f}s: newest deal {s['newest']}, last full day {s['full_day']}, today {s['today']['sales']} sales, bar {dict(kinds)}, Sharjah up to {(s['sharjah'] or {}).get('newest')}")
