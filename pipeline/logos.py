"""Developer logos for the TOP DEVELOPERS panel and the LATEST ticker.

Source, in order of trust:
  1. DLD's developer register (lk_dld_developers.logo_media_url in MotherDuck, served by mobile.dubailand.gov.ae):
     for a brand, the logo of its legal entity with the most sales in the last 365 days that has one;
  2. config/logo_sources.json "urls": a logo file per brand, from the developer's own website;
  3. the developer's homepage ("sites" in logo_sources.json, else the register's contact_url / webpage): the page is
     read and its header logo picked out (page_logos). Project companies are filed under their brand via "alias".

Each logo is cleaned once into public/img/logos/<slug>.png: background keyed out, white parts dropped (they would not
show on the light wall), trimmed and scaled to 96 px high. The page draws it as a CSS mask, so every logo shows as a
navy (or gold) silhouette: one look, gold and blue only, whatever the developer's own colours.
public/img/logos/index.json maps a brand key to its file; the hourly build only reads it (attach), so the GitHub
runner needs no image library. Brands with no logo keep their initials.

Run on this PC when new developers reach the wall (monthly is plenty):

    python -I pipeline/logos.py              # fetch missing logos for every brand that sold in the last 12 months, plus the news developers
    python -I pipeline/logos.py --refresh    # fetch them all again
    python -I pipeline/logos.py --sheet out.png   # also draw contact sheets (original next to cleaned) to check them by eye
    python -I pipeline/logos.py --only "Blue Haven" --refresh   # one brand again
"""
from __future__ import annotations

import argparse
import io
import re
import sys
import urllib.parse
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import CONFIG, ROOT, iso, load_json, now_dubai, save_json  # noqa: E402

IMG = ROOT / "public" / "img" / "logos"
INDEX = IMG / "index.json"
SOURCES = CONFIG / "logo_sources.json"
NAVY = (31, 43, 68)
HEIGHT, MAX_W = 96, 380
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131 Safari/537.36"


def key(name: str | None) -> str:
    return re.sub(r"[^a-z0-9]+", "", (name or "").lower())


def slug(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:60] or "logo"


# ---------------------------------------------------------------------------------------------- the hourly build
def attach(snap: dict) -> dict:
    """Add {"logo": {"file", "ar"}} to developers and to LATEST items that name a developer with a logo on file."""
    idx = load_json(INDEX, {}).get("brands", {})
    alias = load_json(SOURCES, {}).get("alias", {})

    def logo(name):
        e = idx.get(key(alias.get(name, name))) or idx.get(key(name))
        if e and (ROOT / "public" / e["file"]).exists():
            return {"file": e["file"], "ar": round(e["w"] / e["h"], 2)}
        return None

    for d in (snap.get("developers") or []) + ((snap.get("leaders") or {}).get("developers") or []):
        if (lg := logo(d.get("name"))):
            d["logo"] = lg
    for it in snap.get("latest") or []:
        if it.get("dev") and (lg := logo(it["dev"])):
            it["logo"] = lg
    return snap


# ---------------------------------------------------------------------------------------------- cleaning
def clean(data: bytes):
    """Raw logo bytes -> an RGBA silhouette (navy, alpha = the mark), or None if nothing is left."""
    import numpy as np
    from PIL import Image

    head = data[:400].lstrip().lower()
    if head.startswith(b"<svg") or (head.startswith(b"<?xml") and b"<svg" in data[:2000].lower()):
        import cairosvg                                     # developers' own sites publish SVG logos; rasterised here, never served
        data = cairosvg.svg2png(bytestring=data, output_height=400)
    im = Image.open(io.BytesIO(data))
    im.load()
    im = im.convert("RGBA")
    if im.height < 160:                                     # small files: upscale first, for smoother edges
        f = 160 / im.height
        im = im.resize((round(im.width * f), 160), Image.LANCZOS)
    a = np.asarray(im).astype(np.float32)
    rgb, alpha = a[..., :3], a[..., 3] / 255

    def away(colour):                                       # 0 at the colour, 1 once clearly different
        return np.clip((np.sqrt(((rgb - colour) ** 2).sum(-1)) - 18) / 46, 0, 1)

    if (alpha < 0.5).mean() < 0.02:                         # no real transparency: key out the background colour
        border = np.concatenate([rgb[0], rgb[-1], rgb[:, 0], rgb[:, -1]])
        alpha = away(np.median(border, axis=0))
    m = alpha > 0.5
    if m.sum() < 30:
        return None
    # A solid badge (a filled box or disc with the name in white or another colour inside it): the name is what
    # should show. "inside" is the badge with its holes filled: everything not reachable from the edge through
    # transparent pixels. If the opaque part fills most of it, key out the badge colour within it.
    from PIL import ImageDraw
    fill = Image.fromarray(np.pad(m, 1).astype("uint8") * 255)
    ImageDraw.floodfill(fill, (0, 0), 128)
    inside = (np.asarray(fill)[1:-1, 1:-1] != 128)
    ys, xs = np.where(inside)
    badge = False
    if inside.sum() and m.sum() / inside.sum() > 0.6 and inside[ys.min():ys.max() + 1, xs.min():xs.max() + 1].mean() > 0.7:
        px = rgb[m]
        q = (px // 24).astype(int)
        ids = q[:, 0] * 10000 + q[:, 1] * 100 + q[:, 2]
        vals, counts = np.unique(ids, return_counts=True)
        dom = px[ids == vals[counts.argmax()]].mean(0)
        if (ids == vals[counts.argmax()]).mean() > 0.45:   # one colour makes the badge
            a3 = inside * away(dom)
            if (a3 > 0.5).sum() > 0.04 * inside.sum():
                alpha, badge = a3, True
    if not badge:
        white = np.clip((rgb.min(-1) - 212) / 30, 0, 1)     # white parts would not show on the light wall
        a2 = alpha * (1 - white)
        if (a2 > 0.5).sum() > 0.5 * max(1, m.sum()):
            alpha = a2                                      # (a white-only logo, made for dark headers, keeps its shape)
    ys, xs = np.where(alpha > 0.08)
    if len(ys) < 30:
        return None
    pad = max(2, round(0.03 * (ys.max() - ys.min())))
    y0, y1 = max(0, ys.min() - pad), min(alpha.shape[0], ys.max() + pad + 1)
    x0, x1 = max(0, xs.min() - pad), min(alpha.shape[1], xs.max() + pad + 1)
    mask = Image.fromarray((alpha[y0:y1, x0:x1] * 255).astype("uint8"))
    w, h = round(mask.width * HEIGHT / mask.height), HEIGHT
    if w > MAX_W:
        w, h = MAX_W, max(12, round(mask.height * MAX_W / mask.width))
    mask = mask.resize((w, h), Image.LANCZOS)
    out = Image.new("RGBA", mask.size, NAVY + (0,))
    out.putalpha(mask)
    return out


# ---------------------------------------------------------------------------------------------- sources
def dld_candidates(top: int):
    """Brands by 365-day sales value (as the panel names them); per brand, its entities' DLD logo URLs, best first,
    and the websites the registers give for them (lk_dld_developers.contact_url, gov_dld__developers.webpage)."""
    import duckdb
    from dld import brand_name

    con = duckdb.connect("md:najma")
    rows = con.execute("""
        WITH tx AS (SELECT upper(trim(PROJECT_EN)) pk, TRY_CAST(TRANS_VALUE AS DOUBLE) v FROM main.lk_dld_transactions
                    WHERE recorded_to IS NULL AND NOT coalesce(vanished, false) AND PROJECT_EN IS NOT NULL
                      AND TRY_CAST(INSTANCE_DATE AS TIMESTAMP) >= current_date - 365),
             p AS (SELECT upper(trim(name_en)) pk, any_value(developer_number) dn FROM main.lk_d_project WHERE name_en IS NOT NULL GROUP BY 1),
             v AS (SELECT p.dn, sum(tx.v) v FROM tx JOIN p USING (pk) GROUP BY 1),
             lk AS (SELECT CAST(developer_number AS BIGINT) dn, any_value(nullif(trim(logo_media_url), '')) url,
                           any_value(nullif(trim(contact_url), '')) web FROM main.lk_dld_developers GROUP BY 1),
             g AS (SELECT CAST(developer_number AS BIGINT) dn, any_value(nullif(trim(webpage), '')) web FROM main.gov_dld__developers GROUP BY 1)
        SELECT coalesce(b.brand_display, b.developer_name_en) brand, b.developer_number, coalesce(v.v, 0) v, lk.url, coalesce(lk.web, g.web)
        FROM main.lk_developer_brand b LEFT JOIN v ON v.dn = b.developer_number LEFT JOIN lk ON lk.dn = b.developer_number
        LEFT JOIN g ON g.dn = b.developer_number
        ORDER BY v DESC""").fetchall()
    value: dict[str, float] = {}
    urls: dict[str, list[tuple[int, str]]] = {}
    sites: dict[str, list[str]] = {}
    for raw, dn, v, url, web in rows:
        b = brand_name(raw)
        if not b:
            continue
        value[b] = value.get(b, 0) + (v or 0)
        if url:
            urls.setdefault(b, []).append((int(dn), url))
        if web and re.search(r"[a-z0-9-]+\.[a-z]{2,}", web.lower()) and web not in sites.get(b, []):
            sites.setdefault(b, []).append(web)
    ranked = [b for b in sorted(value, key=lambda b: -value[b]) if value[b] > 0][:top]
    return ranked, urls, sites


def get(url: str, html: bool = False):
    url = urllib.parse.quote(url.strip(), safe=":/?&=%#+,;@~")
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "text/html,*/*" if html else "image/*,*/*"})
    with urllib.request.urlopen(req, timeout=20) as r:
        data = r.read(4_000_000)
        return (data.decode("utf-8", "ignore"), r.geturl()) if html else data


NOT_OURS = re.compile(r"partner|award|client|payment|visa|mastercard|whats ?app|app-?store|google-?play|play-?store|sponsor|"
                      r"certif|trakheesi|bayut|property ?finder|dubizzle|facebook|instagram|linkedin|twitter|youtube|tiktok|"
                      r"\bdld\b|\brera\b|loader|flag|arrow|menu|search|close|icon-", re.I)


def page_logos(home: str) -> list[tuple[str, str, bytes | None]]:
    """A developer's homepage -> its likely logo images, best first: (kind, url, inline svg bytes).
    Picks <img> tags that say 'logo' (src, class, alt, id), preferring the page header and SVG files, and inline
    <svg> logos; skips partner, award, payment and social logos. Favicons and share images are never used."""
    home = home.strip()
    if not re.match(r"https?://", home, re.I):
        home = "https://" + home.lstrip("/")
    try:
        html, base = get(home, html=True)
    except Exception:
        html, base = get(re.sub(r"^https://", "http://", home, flags=re.I), html=True)
    low, n = html.lower(), max(len(html), 1)

    def where(pos):
        h, hc = low.rfind("<header", 0, pos), low.rfind("</header", 0, pos)
        f, fc = low.rfind("<footer", 0, pos), low.rfind("</footer", 0, pos)
        return (4 if h > hc else 0) + (-8 if f > fc else 0) + (3 if pos / n < 0.25 else 0)

    found = []
    for m in re.finditer(r"<img\b[^>]*>", html, re.I):
        tag = m.group(0)
        if "logo" not in tag.lower():
            continue
        at = {k.lower(): v for k, v in re.findall(r'([\w:-]+)\s*=\s*["\']([^"\']*)["\']', tag)}
        src = next((at[k] for k in ("data-lazy-src", "data-src", "data-original") if at.get(k)), None) or at.get("src") or ""
        if src.startswith("data:") or not src:
            src = (at.get("srcset") or at.get("data-srcset") or "").split(",")[0].strip().split(" ")[0]
        if not src or src.startswith("data:"):
            continue
        score = 10 + where(m.start()) + (3 if re.search(r"\.svg(\?|$)", src, re.I) else 0) + \
            (3 if re.search(r"custom-logo|site-logo|header-logo|main-logo|navbar-brand|brand-logo", tag, re.I) else 0) - \
            (9 if NOT_OURS.search(tag) else 0) - (3 if re.search(r"white|light|footer", tag, re.I) else 0)
        found.append((score, "img", urllib.parse.urljoin(base, src), None))
    for m in re.finditer(r"<svg\b.*?</svg>", html, re.I | re.S):
        svg = m.group(0)
        ctx = html[max(0, m.start() - 300):m.start()] + svg[:300]
        if "logo" not in ctx.lower() or "<use" in svg.lower() or len(svg) < 400 or NOT_OURS.search(svg[:300]):
            continue
        if "xmlns=" not in svg[:300]:
            svg = svg.replace("<svg", '<svg xmlns="http://www.w3.org/2000/svg"', 1)
        found.append((9 + where(m.start()), "svg", base, svg.encode()))
    found.sort(key=lambda f: -f[0])
    seen, out = set(), []
    for score, kind, u, data in found:
        if score >= 8 and (u, kind) not in seen and len(out) < 4:
            seen.add((u, kind))
            out.append((kind, u, data))
    return out


def fetch_brand(name: str, tries: list[tuple]):
    """Try a brand's sources in order; the first one that cleans to a sensible logo wins."""
    why = "no logo in the DLD register, no website, nothing in logo_sources.json"
    for source, dn, u in tries:
        try:
            cands = [("img", u, None)] if source != "found on website" else page_logos(u)
            if not cands:
                why = f"no logo found on {u}"
            for kind, cu, inline in cands:
                try:
                    data = inline or get(cu)
                    out = clean(data)
                except Exception as e:
                    why = f"{type(e).__name__}: {str(e)[:80]}"
                    continue
                if out is None:
                    why = "nothing left after cleaning"
                    continue
                if source == "found on website" and not 0.7 <= out.width / out.height <= 12:
                    why = f"odd shape on {u}"
                    continue
                return {"source": source, "developer_number": dn or None, "url": cu, "page": u if source == "found on website" else None,
                        "data": data, "out": out}
        except Exception as e:                       # a dead link or site: try the brand's next source
            why = f"{type(e).__name__}: {str(e)[:80]}"
    return {"why": why}


def run(top: int = 2000, refresh: bool = False, sheet: str | None = None, only: list[str] | None = None) -> dict:
    from concurrent.futures import ThreadPoolExecutor

    IMG.mkdir(parents=True, exist_ok=True)
    idx = load_json(INDEX, {"brands": {}, "misses": {}})
    src = load_json(SOURCES, {})
    alias, cfg_urls, cfg_sites = src.get("alias") or {}, src.get("urls") or {}, src.get("sites") or {}
    ranked, urls, sites = dld_candidates(top)
    news_devs = [d.get("brand") for d in load_json(CONFIG / "developers.json", [])]
    news_devs = [re.sub(r"\s*\(.*?\)", "", b).split(" / ")[0].strip() for b in news_devs if b]
    wanted = list(dict.fromkeys(ranked + news_devs + list(cfg_urls) + list(cfg_sites)))
    if only:
        wanted = [b for b in wanted if b in only or alias.get(b) in only]
    by_key_u = {key(b): b for b in urls}
    by_key_s = {key(b): b for b in sites}
    today = now_dubai().date().isoformat()
    skip = set(src.get("skip") or [])
    jobs: dict[str, tuple[str, list]] = {}               # one job per logo: an SPV aliased to its brand shares the brand's
    for b in wanted:
        target = alias.get(b, b)
        k = key(target)
        if b in skip or target in skip:                  # checked by eye: a photo or a typed name, not a logo
            old = idx["brands"].pop(k, None)
            if old and (ROOT / "public" / old["file"]).exists():
                (ROOT / "public" / old["file"]).unlink()
            idx["misses"][k] = {"name": target, "reason": "skipped: the image is not a usable logo (see logo_sources.json)", "tried": today}
            jobs.pop(k, None)
            continue
        if not refresh and k in idx["brands"]:
            continue
        name, tries = jobs.get(k, (target, []))
        for nm in dict.fromkeys([target, b]):
            tries += [("own website", 0, u) for u in [cfg_urls.get(nm)] if u]
            tries += [("DLD developer register", dn, u) for dn, u in urls.get(by_key_u.get(key(nm), nm), [])[:3]]
            tries += [("found on website", 0, u) for u in [cfg_sites.get(nm)] if u]
            tries += [("found on website", 0, u) for u in sites.get(by_key_s.get(key(nm), nm), [])[:2]]
        jobs[k] = (name, list(dict.fromkeys(tries)))
    todo = {k: j for k, j in jobs.items() if j[1]}
    for k, (name, _) in jobs.items():
        if k not in todo:
            idx["misses"][k] = {"name": name, "reason": "no logo in the DLD register, no website, nothing in logo_sources.json", "tried": today}
    print(f"logos: fetching {len(todo)} brands ({sum(1 for j in jobs.values() if not j[1])} have no source)", flush=True)
    shots = []
    with ThreadPoolExecutor(max_workers=16) as pool:
        results = dict(zip(todo, pool.map(lambda j: fetch_brand(*j), todo.values())))
    for k, r in results.items():
        name = todo[k][0]
        if "out" not in r:
            idx["misses"][k] = {"name": name, "reason": r["why"], "tried": today}
            continue
        fn = f"img/logos/{slug(name)}.png"
        r["out"].save(ROOT / "public" / fn, optimize=True)
        idx["brands"][k] = {"name": name, "file": fn, "w": r["out"].width, "h": r["out"].height, "source": r["source"],
                            "developer_number": r["developer_number"], "url": r["url"], "fetched": today}
        if r["page"]:
            idx["brands"][k]["page"] = r["page"]
        idx["misses"].pop(k, None)
        shots.append((name, r["data"], r["out"], r["source"]))
    for k in [k for k in idx["misses"] if k in idx["brands"]]:
        idx["misses"].pop(k)
    idx["updated"] = iso(now_dubai())
    save_json(INDEX, idx)
    print(f"logos: {len(idx['brands'])} on file, {len(shots)} new, {len(idx['misses'])} without a logo")
    if sheet:
        items = shots or [(e["name"], None, ROOT / "public" / e["file"], e.get("source", "")) for e in idx["brands"].values()]
        contact_sheet(items, sheet)
    return idx


def _raster(data: bytes):
    from PIL import Image

    head = data[:400].lstrip().lower()
    if head.startswith(b"<svg") or (head.startswith(b"<?xml") and b"<svg" in data[:2000].lower()):
        import cairosvg
        data = cairosvg.svg2png(bytestring=data, output_height=200)
    return Image.open(io.BytesIO(data)).convert("RGBA")


def contact_sheet(items, path: str, per_page: int = 48) -> list[str]:
    """Original next to cleaned, as the wall's tile shows it, for a check by eye. 48 a page: out.png, out_2.png, ..."""
    from PIL import Image, ImageDraw

    cell_w, cell_h, cols = 520, 120, 4
    pages = []
    for p in range(0, len(items), per_page):
        chunk = items[p:p + per_page]
        rows = (len(chunk) + cols - 1) // cols
        sheet = Image.new("RGB", (cols * cell_w, rows * cell_h), (249, 241, 239))
        d = ImageDraw.Draw(sheet)
        for i, it in enumerate(chunk):
            name, data, out = it[:3]
            tag = it[3] if len(it) > 3 else ""
            x, y = (i % cols) * cell_w, (i // cols) * cell_h
            if isinstance(out, Path):
                out = Image.open(out)
            if data:
                try:
                    raw = _raster(data)
                    raw.thumbnail((200, 84))
                    tile = Image.new("RGBA", (200, 84), (200, 200, 200, 255))
                    tile.alpha_composite(raw, ((200 - raw.width) // 2, (84 - raw.height) // 2))
                    sheet.paste(tile.convert("RGB"), (x + 8, y + 8))
                except Exception:
                    pass
            t = Image.new("RGBA", (192, 96), (255, 255, 255, 255))
            o = out.copy()
            o.thumbnail((176, 80))
            t.alpha_composite(o, ((192 - o.width) // 2, (96 - o.height) // 2))
            sheet.paste(t.convert("RGB"), (x + 216, y + 8))
            d.text((x + 8, y + 98), f"{p + i + 1}. {name[:44]}" + (" [web]" if tag == "found on website" else ""), fill=NAVY)
        fn = path if p == 0 else re.sub(r"(\.\w+)$", rf"_{p // per_page + 1}\1", path)
        sheet.save(fn)
        pages.append(fn)
    print("contact sheets:", ", ".join(pages))
    return pages


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--top", type=int, default=2000, help="brands by 12-month sales value (default: all that sold)")
    ap.add_argument("--refresh", action="store_true")
    ap.add_argument("--sheet")
    ap.add_argument("--only", nargs="*", help="just these brand names")
    a = ap.parse_args()
    run(a.top, a.refresh, a.sheet, a.only)
