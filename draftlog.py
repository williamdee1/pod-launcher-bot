"""Draftmancer draft logs: the file from Draftmancer's Game Logs > Download (DraftLog_<session>.txt, the session's
DraftLog as JSON: users {id: {userName, isBot, picks [{packNum, pickNum, pick [index], booster [card id]}], cards,
decklist {main, side, lands}}}, carddata {card id: card}). Only booster drafts have the picks we show."""
import json

MAX_BYTES = 8_000_000


def slim(c):
    img = c.get("image_uris") or {}
    back = c.get("back") or {}
    return {"name": c.get("name", "?"), "set": c.get("set", ""), "cmc": c.get("cmc", 0), "colors": c.get("colors", []),
            "rarity": c.get("rarity", ""), "type": c.get("type", ""), "cost": c.get("mana_cost", ""),
            "img": img.get("en") or next(iter(img.values()), ""),
            "back": (back.get("image_uris") or {}).get("en", "")}


def parse(raw):
    """{session, time, team, sets, players: [{draftmancer, seat, picks, pool, main, side, lands}], cards}."""
    try:
        d = json.loads(raw)
    except (ValueError, UnicodeDecodeError):
        d = None
    if not isinstance(d, dict) or not isinstance(d.get("users"), dict) or not isinstance(d.get("carddata"), dict):
        raise ValueError("That isn't a Draftmancer draft log. In Draftmancer, open Game Logs and press Download "
                         "on this draft, then attach that DraftLog_....txt file.")
    if d.get("delayed"):
        raise ValueError("This log is still locked (Draftmancer delays logs until the draft ends). Download it "
                         "again once everyone has finished.")
    players, used = [], set()
    for seat, (uid, u) in enumerate(d["users"].items()):
        if u.get("isBot"):
            continue
        picks = []
        for k, pk in enumerate(u.get("picks") or []):
            booster, idx = pk.get("booster"), pk.get("pick")
            if not isinstance(booster, list) or not isinstance(idx, list):
                continue
            picks.append({"p": pk.get("packNum", 0) + 1, "k": pk.get("pickNum", k) + 1,
                          "pick": [booster[i] for i in idx if isinstance(i, int) and 0 <= i < len(booster)],
                          "pack": booster})
            used.update(booster)
        dl = u.get("decklist") or {}
        main, side = list(dl.get("main") or []), list(dl.get("side") or [])
        pool = list(u.get("cards") or [])
        used.update(main, side, pool)
        players.append({"draftmancer": u.get("userName", ""), "seat": seat, "picks": picks, "pool": pool,
                        "main": main, "side": side, "lands": dl.get("lands") or {}})
    if not players:
        raise ValueError("That log has no human players in it.")
    cards = {cid: slim(d["carddata"][cid]) for cid in used if cid in d["carddata"]}
    return {"session": d.get("sessionID", ""), "time": d.get("time"), "team": bool(d.get("teamDraft")),
            "sets": d.get("setRestriction") or [], "players": players, "cards": cards}


def colours(main, cards):
    """A deck's colours from its main deck: each colour with at least 3 cards, in WUBRG order."""
    n = {}
    for cid in main:
        for x in cards.get(cid, {}).get("colors", []):
            n[x] = n.get(x, 0) + 1
    return "".join(x for x in "WUBRG" if n.get(x, 0) >= 3)


def match_players(log, entrants, profiles):
    """Draftmancer name -> Discord user: the name in /profile or the Arena ID (the lobby DM's link joins with it),
    else the display or site name, else the Arena name without its #number (case and spaces ignored). Returns ({draftmancer name: user id}, [unmatched names])."""
    norm = lambda s: "".join((s or "").lower().split())
    keys = {}
    for uid in entrants:
        p = profiles.get(uid)
        if p is None:
            continue
        for k, strength in ((p["draftmancer"], 0), (p["arena"], 0), (p["site_name"], 1), (p["display"], 1),
                            ((p["arena"] or "").split("#")[0], 2)):
            if k and (norm(k) not in keys or keys[norm(k)][1] > strength):
                keys[norm(k)] = (uid, strength)
    found, missing, taken = {}, [], set()
    for pl in log["players"]:
        hit = keys.get(norm(pl["draftmancer"]))
        if hit and hit[0] not in taken:
            found[pl["draftmancer"]] = hit[0]
            taken.add(hit[0])
        else:
            missing.append(pl["draftmancer"])
    left = [u for u in entrants if u not in taken]
    if len(missing) == 1 and len(left) == 1:        # the last one can only be them
        found[missing.pop()] = left[0]
    return found, missing
