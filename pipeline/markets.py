"""Market prices for the MARKETS ticker, week on week.

Gulf indices and UAE shares, oil and metals, FX against the dirham, world indices
the US 10-year yield, the UAE base rate and crypto. Daily closes come from the Yahoo Finance chart endpoint.
CNY and RUB against the dirham, and any FX pair Yahoo misses, come from the
open-source currency API (GitHub: fawazahmed0/exchange-api, served by jsDelivr),
with open.er-api.com as a latest-only fallback.

Symbols, labels, tiers, groups and formats live in config/markets.json.
Week on week = last close against the last close on or before (last date - 7 days).
Futures (symbols ending =F): Yahoo's live price can be for a later contract than its daily closes, and its evening
session carries the same date as the day session. See `_like_for_like`.
A symbol whose last close is more than `stale_days` old is left out and reported
in `sources`. All requests go through common.fetch (common.UA as User-Agent).
"""
from __future__ import annotations

import datetime as dt
import json
import time
import urllib.error
import urllib.parse
from concurrent.futures import ThreadPoolExecutor, wait

from common import CONFIG, fetch, iso, load_json, now_dubai

UTC = dt.timezone.utc
CURRENCY_API = "currency-api"
FEAR_GREED, BASE_RATE = "fear-greed", "base-rate"


class StaleError(ValueError):
    """Last close is too old to show."""


# ---------------------------------------------------------------- helpers

def _get_json(url: str, timeout: float) -> dict:
    _, _, text = fetch(url, timeout=timeout, accept="application/json")
    return json.loads(text)


def _err(e: BaseException) -> str:
    if isinstance(e, urllib.error.HTTPError):
        return f"HTTP {e.code}"
    if isinstance(e, urllib.error.URLError):
        return f"network error: {e.reason}"
    if isinstance(e, TimeoutError):
        return "timeout"
    if isinstance(e, ValueError):
        return str(e)[:200]
    return f"{type(e).__name__}: {e}"[:200]


def _fmt(value: float, spec: dict) -> str:
    d = int(spec.get("decimals", 2))
    return f"{spec.get('prefix', '')}{value:,.{d}f}{spec.get('suffix', '')}"


def _change(last: float, week_ago: float, mode: str, decimals: int) -> tuple[float, str]:
    if mode == "bp":
        return int(round((last - week_ago) * 100)), "bp"
    return round((last / week_ago - 1) * 100, decimals) + 0.0, "%"  # + 0.0 turns -0.0 into 0.0


def _ts_date(ts: float, offset: int = 0) -> dt.date:
    return dt.datetime.fromtimestamp(ts + offset, UTC).date()


# ---------------------------------------------------------------- Yahoo

def _points(result: dict) -> list[tuple[dt.date, int, float]]:
    """[(exchange-local date, unix ts, close)], one per date, oldest first."""
    meta = result.get("meta") or {}
    off = int(meta.get("gmtoffset") or 0)
    stamps = result.get("timestamp") or []
    quote = ((result.get("indicators") or {}).get("quote") or [{}])[0] or {}
    closes = quote.get("close") or []
    by_date: dict[dt.date, tuple[int, float]] = {}
    for ts, close in zip(stamps, closes):
        if ts is None or close is None:
            continue
        by_date[_ts_date(ts, off)] = (int(ts), float(close))
    price, mtime = meta.get("regularMarketPrice"), meta.get("regularMarketTime")
    if price is not None and mtime:
        d = _ts_date(mtime, off)
        if not by_date or d > max(by_date):          # today's bar not in the series yet
            by_date[d] = (int(mtime), float(price))
        elif d == max(by_date) and mtime > by_date[d][0]:
            by_date[d] = (int(mtime), by_date[d][1])  # same close, truer time stamp
    return [(d, ts, c) for d, (ts, c) in sorted(by_date.items())]


def _yahoo_once(symbol: str, rng: str, interval: str, ycfg: dict, timeout: float) -> list:
    last_exc: BaseException | None = None
    for host in ycfg["hosts"]:
        url = ycfg["url"].format(host=host, symbol=urllib.parse.quote(symbol, safe=""), range=rng, interval=interval)
        try:
            data = _get_json(url, timeout)
        except urllib.error.HTTPError as e:
            last_exc = e
            if e.code == 404:  # unknown symbol: the other host will say the same
                break
            continue
        except Exception as e:  # network, timeout, bad JSON: try the next host
            last_exc = e
            continue
        chart = data.get("chart") or {}
        results = chart.get("result") or []
        if not results:
            error = chart.get("error") or {}
            raise ValueError(error.get("description") or "no chart data")
        return _points(results[0])
    raise last_exc or RuntimeError("no Yahoo host configured")


def _yahoo(symbol: str, cfg: dict) -> list:
    """Daily closes. Try range, then fallback_range, then intraday bars (last bar of each day).

    Some symbols (DFM, ADX and Tadawul indices, INRAED=X) answer interval=1d with only
    today's bar, but give a month of history at interval=60m.
    """
    ycfg, timeout = cfg["yahoo"], float(cfg.get("timeout", 12))
    enough = int(ycfg.get("min_closes", 8))
    daily = ycfg.get("interval", "1d")
    points = _yahoo_once(symbol, ycfg["range"], daily, ycfg, timeout)
    tries = []
    if ycfg.get("fallback_range"):
        tries.append((ycfg["fallback_range"], daily))
    intraday = ycfg.get("intraday") or {}
    if intraday.get("interval"):
        tries.append((intraday.get("range", ycfg["range"]), intraday["interval"]))
    for rng, interval in tries:
        if len(points) >= enough:
            break
        try:
            more = _yahoo_once(symbol, rng, interval, ycfg, timeout)
            if len(more) > len(points):
                points = more
        except Exception:
            pass
    return points


def _like_for_like(symbol: str, cfg: dict) -> dict | None:
    """For a futures symbol: the latest session's move and the factor that puts the live price on the same contract as
    the daily closes. On 23 Dec 2026 Brent's daily closes were for one contract ($90.65) and the live price for the next
    ($88.11, previous close $88.45), so a plain comparison read as a 6% fall on a day that was down 0.4%."""
    ycfg, timeout = cfg["yahoo"], float(cfg.get("timeout", 12))
    def result(rng, interval):
        url = ycfg["url"].format(host=ycfg["hosts"][0], symbol=urllib.parse.quote(symbol, safe=""), range=rng, interval=interval)
        return _get_json(url, timeout)["chart"]["result"][0]
    meta, daily = result("1d", "5m")["meta"], result("5d", "1d")
    closes = [c for c in daily["indicators"]["quote"][0]["close"] if c is not None]
    price, prev = meta.get("regularMarketPrice"), meta.get("previousClose") or meta.get("chartPreviousClose")
    if not price or not prev or len(closes) < 2:
        return None
    factor = closes[-2] / prev
    return {"prev": float(prev), "price": float(price), "factor": factor if 0.75 < factor < 1.33 else 1.0}


# ---------------------------------------------------------------- currency API

def _currency_snapshot(urls: list[str], timeout: float, date: str | None = None) -> tuple[dt.date, dict]:
    last_exc: BaseException | None = None
    for url in urls:
        try:
            data = _get_json(url.format(date=date or ""), timeout)
            rates = {k.lower(): float(v) for k, v in (data.get("aed") or {}).items() if isinstance(v, (int, float))}
            if not rates:
                raise ValueError("no AED rates in response")
            return dt.date.fromisoformat(data["date"]), rates
        except Exception as e:
            last_exc = e
    raise last_exc or RuntimeError("no currency API URL configured")


def _currency_rates(cfg: dict) -> dict:
    """Latest and ~7-day-old AED-based rates (units of each currency per 1 AED)."""
    ccfg, timeout = cfg["currency_api"], float(cfg.get("timeout", 12))
    out = {"latest": None, "week_ago": None, "errors": []}
    try:
        out["latest"] = _currency_snapshot(ccfg["latest"], timeout)
    except Exception as e:
        out["errors"].append(f"latest: {_err(e)}")
        try:
            data = _get_json(ccfg["latest_only"], timeout)
            rates = {k.lower(): float(v) for k, v in (data.get("rates") or {}).items() if isinstance(v, (int, float))}
            if not rates:
                raise ValueError("no rates in response")
            out["latest"] = (_ts_date(int(data["time_last_update_unix"])), rates)
            out["errors"].append("latest taken from open.er-api.com")
        except Exception as e2:
            out["errors"].append(f"open.er-api.com: {_err(e2)}")
            return out
    target = out["latest"][0] - dt.timedelta(days=int(cfg.get("lookback_days", 7)))
    last = "not tried"
    for back in range(int(ccfg.get("dated_tries", 3))):  # on or before the target date
        day = (target - dt.timedelta(days=back)).isoformat()
        try:
            out["week_ago"] = _currency_snapshot(ccfg["dated"], timeout, day)
            break
        except Exception as e:
            last = _err(e)
    else:
        out["errors"].append(f"no snapshot on or just before {target.isoformat()} ({last})")
    return out


# ---------------------------------------------------------------- items

def _item(spec: dict, cfg: dict, symbol: str, last: float, week_ago: float, as_of: dt.datetime,
          prev: float | None = None) -> dict:
    fmt = dict(cfg["formats"].get(spec.get("format", ""), {}))
    if "decimals" in spec:
        fmt["decimals"] = spec["decimals"]
    decimals = int(fmt.get("decimals", 2))
    change, unit = _change(last, week_ago, spec.get("change", "pct"),
                           int(spec.get("change_decimals", cfg.get("change_decimals", 1))))
    keep = max(decimals + 2, 2)
    item = {"label": spec["label"], "value": _fmt(last, fmt), "change": change, "unit": unit,
            "kind": "market", "tier": int(spec.get("tier", 4)), "symbol": symbol,
            "last": round(last, keep), "week_ago": round(week_ago, keep), "as_of": iso(as_of)}
    if spec.get("repeat"):                     # shown twice in each loop of the ticker (build_snapshot.markets_band)
        item["repeat"] = True
    if prev:                                   # the latest session's move, for top stories about "today"
        item["day_change"] = _change(last, prev, spec.get("change", "pct"),
                                     int(spec.get("change_decimals", cfg.get("change_decimals", 1))))[0]
    return item


def _from_yahoo(spec: dict, cfg: dict, points: list, now: dt.datetime, future: dict | None = None) -> dict:
    if len(points) < 2:
        raise ValueError(f"only {len(points)} close(s)")
    last_d, last_ts, last_c = points[-1]
    as_of = dt.datetime.fromtimestamp(last_ts, UTC)
    stale = int(cfg.get("stale_days", 5))
    if now - as_of > dt.timedelta(days=stale):
        raise StaleError(f"stale: last close {last_d.isoformat()} is over {stale} days old")
    k = float(spec.get("scale", 1))            # e.g. dollars an ounce into dirhams a gram
    target = last_d - dt.timedelta(days=int(cfg.get("lookback_days", 7)))
    prior = [p for p in points if p[0] <= target]
    if not prior:
        raise ValueError(f"no close on or before {target.isoformat()}")
    if spec["symbol"].endswith("=F"):          # no session move without a like-for-like close
        f = future or {"prev": None, "factor": 1.0}
        return _item(spec, cfg, spec["symbol"], last_c * k, prior[-1][2] / f["factor"] * k, as_of, f["prev"] and f["prev"] * k)
    return _item(spec, cfg, spec["symbol"], last_c * k, prior[-1][2] * k, as_of, points[-2][2] * k)


def _from_currency(spec: dict, cfg: dict, code: str, rates: dict, now: dt.datetime) -> dict:
    if not rates.get("latest"):
        raise ValueError("currency API unavailable")
    if not rates.get("week_ago"):
        raise ValueError("no week-ago snapshot")
    (d_now, r_now), (_, r_wk) = rates["latest"], rates["week_ago"]
    if code not in r_now or code not in r_wk:
        raise ValueError(f"{code.upper()} not in currency API")
    as_of = dt.datetime(d_now.year, d_now.month, d_now.day, tzinfo=UTC)
    stale = int(cfg.get("stale_days", 5))
    if now - as_of > dt.timedelta(days=stale + 1):  # a dated snapshot covers the whole day
        raise StaleError(f"stale: currency API date {d_now.isoformat()}")
    now_rate, wk_rate = r_now[code], r_wk[code]    # units of the currency for one dirham
    if not spec.get("per_dirham"):
        now_rate, wk_rate = 1 / now_rate, 1 / wk_rate
    return _item(spec, cfg, f"{CURRENCY_API}:{code.upper()}", now_rate, wk_rate, as_of)


# ---------------------------------------------------------------- one-off sources

def _fear_greed(spec: dict, cfg: dict) -> dict:
    """Crypto mood, 0 (extreme fear) to 100 (extreme greed), against a week earlier, in points."""
    f = cfg["fear_greed"]
    data = _get_json(f["url"], float(cfg.get("timeout", 12)))["data"]
    now, week = data[0], data[7]
    as_of = dt.datetime.fromtimestamp(int(now["timestamp"]), UTC)
    if dt.datetime.now(UTC) - as_of > dt.timedelta(days=3):
        raise StaleError(f"stale: {as_of:%Y-%m-%d}")
    if not 0 <= int(now["value"]) <= 100:
        raise ValueError("value out of range")
    return {"label": spec["label"], "value": f"{int(now['value'])} · {now['value_classification']} ({f['credit']})".upper(),
            "change": int(now["value"]) - int(week["value"]), "unit": "pts", "kind": "market", "tier": int(spec.get("tier", 4)),
            "symbol": FEAR_GREED, "last": int(now["value"]), "week_ago": int(week["value"]), "as_of": iso(as_of)}


def _base_rate(spec: dict, cfg: dict) -> dict:
    """The UAE base rate from config, shown only while the Fed's range is still the one it was set against."""
    b = cfg["base_rate"]
    fed = _get_json(b["fed_url"], float(cfg.get("timeout", 12)))["refRates"][0]
    if abs(float(fed["targetRateTo"]) - float(b["fed_top"])) > 0.001:
        raise ValueError(f"the Fed's top rate is now {fed['targetRateTo']}%: update base_rate in markets.json")
    since = dt.date.fromisoformat(b["since"])
    recent = (now_dubai().date() - since).days < int(cfg.get("lookback_days", 7))
    as_of = dt.datetime.fromisoformat(fed["effectiveDate"]).replace(tzinfo=UTC)
    return _item(spec, cfg, BASE_RATE, float(b["rate"]), float(b["previous"] if recent else b["rate"]), as_of)


EXTRA = {FEAR_GREED: _fear_greed, BASE_RATE: _base_rate}


# ---------------------------------------------------------------- collect

def collect() -> dict:
    started = now_dubai()
    cfg = load_json(CONFIG / "markets.json", None)
    if not isinstance(cfg, dict) or not cfg.get("items"):
        return {"items": [], "sources": [{"name": "config/markets.json", "ok": False, "error": "missing or invalid"}],
                "generated_at": iso(started)}

    specs = [s for s in cfg["items"] if s.get("enabled", True) and s.get("label")]
    yahoo_syms = list(dict.fromkeys(s["symbol"] for s in specs if s.get("source", "yahoo") == "yahoo" and s.get("symbol")))
    deadline = float(cfg.get("deadline", 75))

    pool = ThreadPoolExecutor(max_workers=int(cfg.get("workers", 8)), thread_name_prefix="markets")
    fx_future = pool.submit(_currency_rates, cfg)
    futures = {sym: pool.submit(_yahoo, sym, cfg) for sym in yahoo_syms}
    contracts = {sym: pool.submit(_like_for_like, sym, cfg) for sym in yahoo_syms if sym.endswith("=F")}
    extra = {s["source"]: pool.submit(EXTRA[s["source"]], s, cfg) for s in specs if s.get("source") in EXTRA}
    t0 = time.monotonic()
    wait([fx_future, *futures.values(), *contracts.values(), *extra.values()], timeout=deadline)
    pool.shutdown(wait=False, cancel_futures=True)

    def result(fut):
        if not fut.done():
            return None, f"timeout after {int(time.monotonic() - t0)} s"
        try:
            return fut.result(), None
        except Exception as e:
            return None, _err(e)

    rates, rates_err = result(fx_future)
    rates = rates or {"latest": None, "week_ago": None, "errors": [rates_err]}
    now = now_dubai()
    items, sources = [], []
    group_rank = {g: i for i, g in enumerate(cfg.get("group_order", []))}

    for idx, spec in enumerate(specs):
        rank = (group_rank.get(spec.get("group"), len(group_rank)), idx)
        if spec.get("source") in extra:
            item, error = result(extra[spec["source"]])
            if item:
                items.append((rank, {**item, "repeat": True} if spec.get("repeat") else item))
            sources.append({"name": spec["source"], "ok": item is not None, "error": error})
            continue
        if spec.get("source", "yahoo") == CURRENCY_API:
            code = str(spec.get("currency", "")).lower()
            name = f"{CURRENCY_API}:{code.upper()}"
            try:
                items.append((rank, _from_currency(spec, cfg, code, rates, now)))
                sources.append({"name": name, "ok": True, "error": None})
            except Exception as e:
                sources.append({"name": name, "ok": False, "error": _err(e)})
            continue

        sym = spec.get("symbol")
        if not sym:
            continue
        points, error = result(futures[sym])
        item = None
        if points is not None:
            try:
                item = _from_yahoo(spec, cfg, points, now, result(contracts[sym])[0] if sym in contracts else None)
            except Exception as e:
                error = _err(e)
        if item:
            items.append((rank, item))
            sources.append({"name": sym, "ok": True, "error": None})
            continue
        code = str(spec.get("fallback_currency") or "").lower()
        if code:
            try:
                item = _from_currency(spec, cfg, code, rates, now)
                items.append((rank, item))
                sources.append({"name": sym, "ok": False, "error": f"{error}; used {item['symbol']} instead"})
                sources.append({"name": item["symbol"], "ok": True, "error": None})
                continue
            except Exception as e:
                error = f"{error}; {CURRENCY_API} fallback failed: {_err(e)}"
        sources.append({"name": sym, "ok": False, "error": error})

    sources.append({"name": CURRENCY_API, "ok": bool(rates.get("latest") and rates.get("week_ago")),
                    "error": "; ".join(e for e in rates.get("errors", []) if e) or None})
    items.sort(key=lambda pair: pair[0])
    return {"items": [it for _, it in items], "sources": sources, "generated_at": iso(now_dubai())}


if __name__ == "__main__":
    print(json.dumps(collect(), indent=1, ensure_ascii=False))
