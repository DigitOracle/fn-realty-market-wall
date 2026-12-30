"""The newest Sharjah sales, from the public "trading" page of the Sharjah Real Estate Registration Department.

live_deals.py calls this at the five daily checks and puts the answer into public/data/deals.json, so it costs no publish of its own.
A failure never stops the Dubai deals: the last Sharjah answer stays, and the page drops it once it is six days old.

What the source is and is not (looked at on 29 and 30 December 2026):
  - it lists the last two working days only, with a date but no time (Sharjah works Monday to Thursday);
  - it is not every sale: 24 and 48 a day, while the department counted 2,476 for November. So never show its count as Sharjah's total;
  - it labels land, built land and apartments. Nothing says off-plan or ready;
  - very low prices are part shares or transfers, so deals under SMALL are left out, and no price per square foot is shown.
No names of buyers, sellers or brokers are in the source, and none are written.

    python pipeline/sharjah.py                          # prints what the wall would show; writes nothing
"""
from __future__ import annotations

import collections
import datetime as dt
import json
import re
import sys
from pathlib import Path

import requests

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import OUT, iso, now_dubai  # noqa: E402

URL = "https://cms-proxy.shjrerd.gov.ae/api/CmsReport/GetTicker?count=300"
HEADERS = {"User-Agent": "market-wall/1.0 (python-requests; open-data reader)", "Accept": "application/json"}
SOURCE = "Sharjah Real Estate Registration Department"
LOG = Path(__file__).resolve().parent / "state" / "sharjah_sales.csv"      # every sale seen: the source forgets them after two days
SMALL, HUGE = 100_000, 2_000_000_000        # AED: outside this it is a part share, a transfer or a typing error
BAR = 12                                    # lines in the bar; the same kind of property in the same area on one day shares a line
WHAT = {"land": "land", "built land": "built land", "apartment": "apartment"}


def fetch(tries: int = 2) -> list[dict]:
    err = None
    for _ in range(tries):
        try:
            r = requests.get(URL, headers=HEADERS, timeout=20)
            r.raise_for_status()
            rows = r.json().get("data") or []
            if not rows:
                raise RuntimeError("no sales in the answer")
            return rows
        except (requests.RequestException, RuntimeError, ValueError, AttributeError) as e:
            err = e
    raise RuntimeError(f"no usable answer: {err}")


def area(raw: str) -> str:
    """'AL SAJAA INDUSTRIAL' and 'al khan' to 'Al Sajaa Industrial' and 'Al Khan'."""
    return " ".join(w[:1].upper() + w[1:].lower() for w in re.split(r"[\s/]+", raw.strip()) if w)


def tidy(rows: list[dict]) -> list[list]:
    """[contract number, day, what, area, AED, square feet], newest first, one per contract."""
    out, last = {}, str(now_dubai().date())
    for x in rows:
        try:
            no, day, aed, sqft = int(x["rscContNo"]), str(dt.date.fromisoformat(x["transDate"][:10])), round(x["rscContAmt"]), round(x.get("ft") or 0)
            what, place = (x.get("rscEngDesc") or "").strip().lower(), area(x.get("edescription") or "")
        except (KeyError, TypeError, ValueError):
            continue
        if place and what and day <= last:
            out[no] = [no, day, WHAT.get(what, what), place, aed, sqft]
    return sorted(out.values(), key=lambda s: (s[1], s[0]), reverse=True)


def lines(sales: list[list]) -> list[dict]:
    """The bar: newest day first, and within a day the most money first."""
    out, worth = {}, collections.Counter()
    for _, day, what, place, aed, sqft in sales:
        if not SMALL <= aed <= HUGE:
            continue
        k = (day, what, place)
        worth[k] += aed
        if k in out:
            out[k]["n"] += 1
            out[k]["aed"] = min(out[k]["aed"], aed)                          # shown as "from AED ..."
        else:
            out[k] = {"at": day, "kind": "sharjah", "what": what, "area": place, "aed": aed, "sqft": sqft or None, "n": 1}
    return [out[k] for k in sorted(out, key=lambda k: (k[0], worth[k]), reverse=True)][:BAR]


def block() -> dict:
    sales = tidy(fetch())
    show = lines(sales)
    if not show:
        raise RuntimeError("no sale worth a line")
    return {"checked_at": iso(now_dubai()), "newest": sales[0][1], "source": SOURCE, "deals": show, "all": sales}


def latest(file: Path = OUT / "deals.json") -> dict | None:
    """The newest answer, or the last one kept in deals.json when the source does not answer."""
    try:
        return block()
    except Exception as e:                                                   # noqa: BLE001  whatever goes wrong here, Dubai goes on
        print(f"Sharjah: {e}; keeping the last answer")
        try:
            return json.loads(file.read_text(encoding="utf-8")).get("sharjah")
        except (OSError, ValueError, AttributeError):
            return None


def keep(file: Path = OUT / "deals.json", log: Path = LOG) -> int:
    """Adds the sales in deals.json that the log does not have yet. Called by build_snapshot.py, which GitHub commits."""
    sales = (json.loads(file.read_text(encoding="utf-8")).get("sharjah") or {}).get("all") or []
    head = "contract,day,what,area,aed,sqft\n"
    text = log.read_text(encoding="utf-8") if log.exists() else head
    have = {ln.split(",", 1)[0] for ln in text.splitlines()[1:]}
    new = [s for s in reversed(sales) if str(s[0]) not in have]
    if new:
        text += "".join(",".join(str(v).replace(",", " ") for v in s) + "\n" for s in new)
        log.write_text(text, encoding="utf-8", newline="\n")
    return len(new)


if __name__ == "__main__":
    b = block()
    print(f"{len(b['all'])} sales, newest {b['newest']}, {len(b['deals'])} lines")
    for d in b["deals"]:
        print(f"  {d['at']}  {d['n']:>2} x {d['what']}, {d['area']}: from AED {d['aed']:,}")
