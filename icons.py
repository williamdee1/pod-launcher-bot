"""Set icons for formats: finds the format's Magic set on Scryfall (by code like "FIN" or name like "Final Fantasy")
and turns its set symbol into a square PNG for a Discord emoji: white with a dark outline, so it reads on the green
buttons and in both Discord themes. Cubes and anything Scryfall doesn't know get no icon."""
import re

import aiohttp
import resvg_py

SCRYFALL = "https://api.scryfall.com/sets"
HEADERS = {"User-Agent": "PodLauncherBot/1.0", "Accept": "application/json"}
DRAFTABLE = ("expansion", "core", "draft_innovation", "masters", "funny", "alchemy")

_sets = None


async def scryfall_sets(session):
    global _sets
    if _sets is None:
        async with session.get(SCRYFALL, headers=HEADERS) as r:
            r.raise_for_status()
            _sets = (await r.json())["data"]
    return _sets


CUBES = ["Arena Cube", "Vintage Cube", "Peasant Cube", "Chaos Draft"]


async def load_sets():
    """Fetch Scryfall's set list once (the format suggestions and set icons share it)."""
    async with aiohttp.ClientSession() as session:
        return await scryfall_sets(session)


def format_names(today=None):
    """Draftable formats to suggest, newest first: sets that come in draft boosters (released, or out within two
    months) as (name, code), then common cubes (code "")."""
    import datetime as dt
    today = today or dt.date.today()
    soon = (today + dt.timedelta(days=60)).isoformat()
    out = []
    for s in _sets or []:
        if (s["set_type"] in ("expansion", "core", "draft_innovation", "masters") and not s.get("digital")
                and s.get("released_at", "9999") <= soon and s.get("card_count", 0) >= 100
                and "jumpstart" not in s["name"].lower()):
            out.append((s["name"], s["code"].upper(), s.get("released_at", "")))
    out.sort(key=lambda x: x[2], reverse=True)
    return [(n, c) for n, c, _ in out] + [(c, "") for c in CUBES]


def find_set(sets, fmt):
    """The set a format names: its code ("FIN"), its name ("Final Fantasy"), or a name it starts with
    ("Final Fantasy Flashback"). None for cubes and unknown formats."""
    f = fmt.strip().lower()
    if not f or "cube" in f:
        return None
    main = [s for s in sets if s["set_type"] in DRAFTABLE and not s.get("digital") or s["set_type"] == "alchemy"]
    for s in main:
        if f == s["code"] or f == s["name"].lower():
            return s
    hits = [s for s in main if f.startswith(s["name"].lower() + " ") or f.startswith(s["code"] + " ")]
    return max(hits, key=lambda s: len(s["name"])) if hits else None


def square_svg(svg):
    """Centre the symbol in a square canvas (Discord shows emoji square) and make it white with a dark outline."""
    m = re.search(r'viewBox="([-\d.\s,]+)"', svg)
    x, y, w, h = (float(v) for v in re.split(r"[\s,]+", m[1].strip())) if m else (0, 0, 100, 100)
    side = max(w, h) * 1.08
    box = f'{x - (side - w) / 2:.2f} {y - (side - h) / 2:.2f} {side:.2f} {side:.2f}'
    svg = re.sub(r'viewBox="[^"]*"', f'viewBox="{box}"', svg, count=1) if m else svg
    svg = re.sub(r'(<svg[^>]*?)\s(width|height)="[^"]*"', r"\1", svg)
    svg = re.sub(r'(<svg[^>]*?)\s(width|height)="[^"]*"', r"\1", svg)
    stroke = side * 0.035
    style = (f"<style>path,polygon,circle,ellipse,rect{{fill:#ffffff !important;stroke:#1c1c1c !important;"
             f"stroke-width:{stroke:.2f}px;stroke-linejoin:round;paint-order:stroke}}</style>")
    return re.sub(r"(<svg[^>]*>)", r"\1" + style, svg, count=1)


def render_png(svg, size=128):
    return bytes(resvg_py.svg_to_bytes(svg_string=square_svg(svg), width=size, height=size))


async def set_icon(session, fmt):
    """(set code, PNG bytes) for a format, or None."""
    s = find_set(await scryfall_sets(session), fmt)
    if s is None:
        return None
    async with session.get(s["icon_svg_uri"], headers={"User-Agent": HEADERS["User-Agent"]}) as r:
        r.raise_for_status()
        svg = await r.text()
    return s["code"], render_png(svg)


async def _demo(formats, out):
    import os
    async with aiohttp.ClientSession() as session:
        for f in formats:
            got = await set_icon(session, f)
            print(f, "->", got and got[0])
            if got:
                open(os.path.join(out, f"{got[0]}.png"), "wb").write(got[1])


if __name__ == "__main__":
    import asyncio
    import sys
    asyncio.run(_demo(sys.argv[2:], sys.argv[1]))
