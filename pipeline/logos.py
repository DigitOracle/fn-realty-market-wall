"""Developer logos for the TOP DEVELOPERS panel and the LATEST ticker.

Source, in order of trust:
  1. DLD's developer register (lk_dld_developers.logo_media_url in MotherDuck, served by mobile.dubailand.gov.ae):
     for a brand, the logo of its legal entity with the most sales in the last 365 days that has one;
  2. config/logo_sources.json: a logo URL per brand, for brands DLD holds no logo for (their own websites).

Each logo is cleaned once into public/img/logos/<slug>.png: background keyed out, white parts dropped (they would not
show on the light wall), trimmed and scaled to 96 px high. The page draws it as a CSS mask, so every logo shows as a
navy (or gold) silhouette: one look, gold and blue only, whatever the developer's own colours.
public/img/logos/index.json maps a brand key to its file; the hourly build only reads it (attach), so the GitHub
runner needs no image library. Brands with no logo keep their initials.

Run on this PC when new developers reach the wall (monthly is plenty):

    python -I pipeline/logos.py              # fetch missing logos for the top 300 brands by sales, plus the news developers
    python -I pipeline/logos.py --refresh    # fetch them all again
    python -I pipeline/logos.py --sheet out.png   # also draw a contact sheet (original next to cleaned) to check them by eye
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

    for d in snap.get("developers") or []:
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
def dld_candidates(top: int) -> tuple[list[str], dict[str, list[tuple[int, str]]]]:
    """Brands by 365-day sales value (as the panel names them) and, per brand, its entities' DLD logo URLs, best first."""
    import duckdb
    from dld import brand_name

    con = duckdb.connect("md:najma")
    rows = con.execute("""
        WITH tx AS (SELECT upper(trim(PROJECT_EN)) pk, TRY_CAST(TRANS_VALUE AS DOUBLE) v FROM main.lk_dld_transactions
                    WHERE recorded_to IS NULL AND NOT coalesce(vanished, false) AND PROJECT_EN IS NOT NULL
                      AND TRY_CAST(INSTANCE_DATE AS TIMESTAMP) >= current_date - 365),
             p AS (SELECT upper(trim(name_en)) pk, any_value(developer_number) dn FROM main.lk_d_project WHERE name_en IS NOT NULL GROUP BY 1),
             v AS (SELECT p.dn, sum(tx.v) v FROM tx JOIN p USING (pk) GROUP BY 1),
             lg AS (SELECT CAST(developer_number AS BIGINT) dn, any_value(trim(logo_media_url)) url FROM main.lk_dld_developers
                    WHERE logo_media_url IS NOT NULL GROUP BY 1)
        SELECT coalesce(b.brand_display, b.developer_name_en) brand, b.developer_number, coalesce(v.v, 0) v, lg.url
        FROM main.lk_developer_brand b LEFT JOIN v ON v.dn = b.developer_number LEFT JOIN lg ON lg.dn = b.developer_number
        ORDER BY v DESC""").fetchall()
    value: dict[str, float] = {}
    urls: dict[str, list[tuple[int, str]]] = {}
    for raw, dn, v, url in rows:
        b = brand_name(raw)
        if not b:
            continue
        value[b] = value.get(b, 0) + (v or 0)
        if url:
            urls.setdefault(b, []).append((int(dn), url))
    ranked = [b for b in sorted(value, key=lambda b: -value[b]) if value[b] > 0][:top]
    return ranked, urls


def get(url: str) -> bytes:
    url = urllib.parse.quote(url.strip(), safe=":/?&=%#+,;@")
    return urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "image/*,*/*"}), timeout=25).read(4_000_000)


def run(top: int = 300, refresh: bool = False, sheet: str | None = None) -> dict:
    IMG.mkdir(parents=True, exist_ok=True)
    idx = load_json(INDEX, {"brands": {}, "misses": {}})
    src = load_json(SOURCES, {})
    ranked, urls = dld_candidates(top)
    news_devs = [d.get("brand") for d in load_json(CONFIG / "developers.json", [])]
    news_devs = [re.sub(r"\s*\(.*?\)", "", b).split(" / ")[0].strip() for b in news_devs if b]
    wanted = list(dict.fromkeys(ranked + news_devs + list((src.get("urls") or {}).keys())))
    by_key = {key(b): b for b in urls}
    today = now_dubai().date().isoformat()
    shots = []
    skip = set(src.get("skip") or [])
    for b in wanted:
        k = key(src.get("alias", {}).get(b, b))
        if b in skip:                                    # checked by eye: a photo or a typed name, not a logo
            old = idx["brands"].pop(k, None)
            if old and (ROOT / "public" / old["file"]).exists():
                (ROOT / "public" / old["file"]).unlink()
            idx["misses"][k] = {"name": b, "reason": "skipped: the DLD image is not a logo (see logo_sources.json)", "tried": today}
            continue
        if not refresh and k in idx["brands"]:
            continue
        tries = [("own website", 0, u) for u in [(src.get("urls") or {}).get(b)] if u] + \
                [("DLD developer register", dn, u) for dn, u in urls.get(by_key.get(k, b), [])[:3]]
        if not tries:
            idx["misses"][k] = {"name": b, "reason": "no logo in the DLD register and none in logo_sources.json", "tried": today}
            continue
        why = ""
        for source, dn, u in tries:
            try:
                data = get(u)
                out = clean(data)
                if out is None:
                    why = "nothing left after cleaning"
                    continue
            except Exception as e:                       # a dead link: try the brand's next entity
                why = f"{type(e).__name__}: {str(e)[:80]}"
                continue
            fn = f"img/logos/{slug(b)}.png"
            out.save(ROOT / "public" / fn, optimize=True)
            idx["brands"][k] = {"name": b, "file": fn, "w": out.width, "h": out.height, "source": source,
                                "developer_number": dn or None, "url": u, "fetched": today}
            idx["misses"].pop(k, None)
            shots.append((b, data, out))
            break
        else:
            idx["misses"][k] = {"name": b, "reason": why, "tried": today}
    idx["updated"] = iso(now_dubai())
    save_json(INDEX, idx)
    print(f"logos: {len(idx['brands'])} on file, {len(shots)} new, {len(idx['misses'])} without a logo")
    if sheet:
        contact_sheet([(e["name"], None, ROOT / "public" / e["file"]) for e in idx["brands"].values()] if not shots else shots, sheet)
    return idx


def contact_sheet(items, path: str) -> None:
    """Original next to cleaned, as the wall's tile shows it (96 x 48 at 2x), for a check by eye."""
    from PIL import Image, ImageDraw

    cell_w, cell_h, cols = 520, 120, 4
    rows = (len(items) + cols - 1) // cols
    sheet = Image.new("RGB", (cols * cell_w, rows * cell_h), (249, 241, 239))
    d = ImageDraw.Draw(sheet)
    for i, (name, data, out) in enumerate(items):
        x, y = (i % cols) * cell_w, (i // cols) * cell_h
        if isinstance(out, Path):
            out = Image.open(out)
        if data:
            raw = Image.open(io.BytesIO(data)).convert("RGBA")
            raw.thumbnail((200, 84))
            tile = Image.new("RGBA", (200, 84), (200, 200, 200, 255))
            tile.alpha_composite(raw, ((200 - raw.width) // 2, (84 - raw.height) // 2))
            sheet.paste(tile.convert("RGB"), (x + 8, y + 8))
        t = Image.new("RGBA", (192, 96), (255, 255, 255, 255))
        o = out.copy()
        o.thumbnail((176, 80))
        t.alpha_composite(o, ((192 - o.width) // 2, (96 - o.height) // 2))
        sheet.paste(t.convert("RGB"), (x + 216, y + 8))
        d.text((x + 8, y + 98), name[:60], fill=NAVY)
    sheet.save(path)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--top", type=int, default=300)
    ap.add_argument("--refresh", action="store_true")
    ap.add_argument("--sheet")
    a = ap.parse_args()
    run(a.top, a.refresh, a.sheet)
