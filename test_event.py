"""Offline check of a pod's event: Draftmancer log, Swiss rounds reported by button, final standings, the site's data,
and a 6-player team draft.  python test_event.py [out_dir] [cards.json]
(out_dir gets the site data, for a local look at docs/; cards.json: real cards in Draftmancer's card shape.)"""
import asyncio
import json
import random
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace as NS

import bot as B
import draftlog
import publish
import tournament
from launcher import Config
from store import Store

sent = []

DMS = []


class FakeUser:
    def __init__(self, uid):
        self.id = uid

    async def send(self, content=None, embed=None, view=None, **_):
        DMS.append((self.id, embed.title if embed else content, view))
BOT = []


class Msg:
    def __init__(self, ch, content=None, embed=None, view=None):
        self.id, self.content, self.embed, self.view = 7000 + len(sent), content, embed, view
        self.jump_url = f"https://discord.com/channels/1/{ch.id}/{self.id}"

    async def edit(self, content=None, embed=None, view=None, **_):
        self.embed, self.view = embed or self.embed, view if view is not None else self.view


class Chan:
    def __init__(self, cid, name):
        self.id, self.name, self.msgs, self.mention = cid, name, {}, f"#{name}"
        self.guild, self.jump_url = NS(id=1), f"https://discord.com/channels/1/{cid}"

    async def send(self, content=None, embed=None, view=None, **_):
        m = Msg(self, content, embed, view)
        sent.append((self.name, content, embed))
        self.msgs[m.id] = m
        return m

    def get_partial_message(self, mid):
        return self.msgs[mid]


class Resp:
    def __init__(self):
        self.done, self.view = False, None

    def is_done(self):
        return self.done

    async def send_message(self, text=None, view=None, **_):
        self.done, self.view = True, view
        sent.append(("ephemeral", text, None))

    async def edit_message(self, content=None, view=None, **_):
        self.done = True
        sent.append(("ephemeral-edit", content, None))

    async def defer(self, **_):
        self.done = True


def inter(uid, organiser=False, channel_id=None):
    async def follow(text, **_):
        sent.append(("ephemeral", text, None))
    user = NS(id=uid, mention=f"<@{uid}>", display_name=f"P{uid}", name=f"p{uid}",
              guild_permissions=NS(manage_guild=organiser), roles=[])
    return NS(user=user, response=Resp(), followup=NS(send=follow), channel_id=channel_id, client=BOT[0])


def fake_log(names, cards, rng, team=False):
    """A Draftmancer DraftLog for an 8-pack-of-14 draft by `names`, picks at random-ish, decks in the top 2 colours."""
    n, ids = len(names), [c["id"] for c in cards]
    carddata = {c["id"]: c for c in cards}
    boosters = [rng.sample(ids, 14) for _ in range(3 * n)]
    users = {f"u{i}": {"userID": f"u{i}", "userName": nm, "isBot": False, "picks": [], "cards": []}
             for i, nm in enumerate(names)}
    order = list(users)
    for r in range(3):
        packs = [list(boosters[r * n + s]) for s in range(n)]
        d = 1 if r != 1 else -1
        for k in range(14):
            for s in range(n):
                p = packs[(s - d * k) % n]
                i = max(range(len(p)), key=lambda j: ({"mythic": 4, "rare": 3, "uncommon": 2}.get(
                    carddata[p[j]]["rarity"], 1) + rng.random() * 2))
                users[order[s]]["picks"].append({"packNum": r, "pickNum": k, "pick": [i], "booster": list(p)})
                users[order[s]]["cards"].append(p[i])
            for s in range(n):
                p = packs[(s - d * k) % n]
                p.pop(users[order[s]]["picks"][-1]["pick"][0])
    for u in users.values():
        cnt = {}
        for cid in u["cards"]:
            for x in carddata[cid]["colors"]:
                cnt[x] = cnt.get(x, 0) + 1
        two = sorted(cnt, key=lambda x: -cnt[x])[:2]
        main = [c for c in u["cards"] if carddata[c]["colors"] and set(carddata[c]["colors"]) <= set(two)][:23]
        u["decklist"] = {"main": main, "side": [c for c in u["cards"] if c not in main],
                         "lands": {two[0]: 9, two[1]: 8} if len(two) == 2 else {}}
    return {"version": "2.1", "type": "Draft", "sessionID": "test-session", "time": 0, "setRestriction": ["fra"],
            "useCustomBoosters": False, "boosters": boosters, "carddata": carddata, "users": users,
            "delayed": False, "teamDraft": team}


class Attachment:
    def __init__(self, raw):
        self.filename, self.raw, self.size = "DraftLog_test.txt", raw, len(raw)

    async def read(self):
        return self.raw.encode()


async def run_event(b, rng, cards, n, kind, start_ts, name, upload="before"):
    """upload: "before" (log in before matches), "dm" (the host claims hosting, then drops it in the DM), "none"."""
    lid = b.store.add_launcher(f"2026-12-{20 + n % 7}", 1)
    pid = b.store.add_pod(lid, name, "🌅", "Reality Fracture", "", start_ts, session="s")
    th = Chan(900 + pid, f"thread{pid}")
    b.threads[th.id] = th
    b.store.update_pod(pid, thread_id=th.id, closed=1, lobby_sent=1)
    uids = [100 + pid * 10 + i for i in range(n)]
    for u in uids:
        b.store.join(pid, u)
        b.store.seen(u, f"Player {u}")
    b.store.set_profile(uids[0], draftmancer="DM-Name")          # a /profile Draftmancer name
    names = ["DM-Name"] + [f"Player {u}" for u in uids[1:-1]] + ["someone-else"]   # last: matched as the only one left
    raw = json.dumps(fake_log(names, cards, rng, team=kind == "team"))
    lg = draftlog.parse(raw)
    found, missing = draftlog.match_players(lg, uids, b.store.profiles())
    assert len(found) == n and not missing, (found, missing)
    if upload == "before":
        b.store.set_log(pid, raw, uids[0])
    if upload == "dm":
        await B.HostButton(pid).callback(inter(uids[1]))
        assert b.store.pod(pid)["host"] == uids[1]

    i = inter(uids[0], channel_id=th.id)
    if kind == "team":
        await b.start_event(i, b.store.pod(pid), "team")
    else:
        await B.begin(i, pid)
    pod = b.store.pod(pid)
    assert pod["stage"] == "playing" and pod["round"] == 1
    asked = [d for d in DMS if "save the" in d[1] and name in d[1]]
    if upload == "dm":                       # the host is asked, and drops the file into the DM
        assert [d[0] for d in asked] == [uids[1]], asked
        replies = []

        async def reply(text):
            replies.append(text)
        await b.on_message(NS(author=NS(id=uids[1], bot=False, mention=f"<@{uids[1]}>"), guild=None,
                              attachments=[Attachment(raw)], reply=reply))
        assert b.store.log(pid) and "Saved the draft log" in replies[-1], replies
    elif upload == "none":                   # no host claimed: whoever started the matches is asked
        assert [d[0] for d in asked] == [uids[0]], asked
    else:
        assert not asked
    if kind == "swiss":                                        # round 1 across the table: seat i vs seat i + n/2
        r1 = b.store.matches(pid, 1)
        seat = {e["user_id"]: e["seat"] for e in b.store.entrants(pid)}
        r1 = [m for m in r1 if m["b"] is not None]
        assert all(abs(seat[m["a"]] - seat[m["b"]]) == len(r1) for m in r1), [(seat[m["a"]], seat[m["b"]]) for m in r1]
    while b.store.pod(pid)["stage"] == "playing":
        r = b.store.pod(pid)["round"]
        for m in b.store.matches(pid, r):
            if m["b"] is None:
                continue
            aw, bw = rng.choice([(2, 0), (2, 1), (1, 2), (0, 2)])
            who = m["a"] if rng.random() < .5 else m["b"]
            await b.record(inter(who), m["id"], aw, bw)
    ms = [dict(m) for m in b.store.matches(pid)]
    pairs = [frozenset((m["a"], m["b"])) for m in ms if m["b"]]
    assert len(pairs) == len(set(pairs)), "rematch"
    assert max(m["round"] for m in ms) == (3 if kind == "swiss" else 3)
    return pid, uids


async def main():
    out = Path(sys.argv[1]) if len(sys.argv) > 1 else None
    cards = json.load(open(sys.argv[2])) if len(sys.argv) > 2 else [
        {"id": f"c{i}", "name": f"Card {i}", "cmc": i % 6, "colors": [["W"], ["U"], ["B"], ["R"], ["G"], []][i % 6],
         "set": "fra", "rarity": ["common", "uncommon", "rare"][i % 3], "type": "Creature" if i % 2 else "Instant",
         "mana_cost": "", "image_uris": {}} for i in range(200)]
    rng = random.Random(7)
    tmp = Path(tempfile.mkdtemp())
    cfg = Config(timezone="Europe/London", thread_at=5, rounds=3, site_url="https://example.github.io/pods/")
    b = B.PodBot.__new__(B.PodBot)
    b.cfg, b.store = cfg, Store(tmp / "t.db")
    BOT.append(b)
    b.locks, b.dirty, b.summaries, b.icons, b.set_codes = {}, set(), {}, {}, {"reality fracture": "fra"}
    ch = Chan(1, "coordination")
    b.threads = {}
    b.get_channel = lambda i: ch if i == 1 else b.threads.get(i)
    b.get_user = FakeUser
    b.store.set("channel_id", 1)

    pid, uids = await run_event(b, rng, cards, 8, "swiss", 1797966000, "Early Pod")
    rounds_dm = [d for d in DMS if d[0] in uids and "Round" in d[1] and "of 3" in d[1]]
    results_dm = [d for d in DMS if d[0] in uids and "reported" in d[1]]
    assert len(rounds_dm) == 24 and len(results_dm) == 24, (len(rounds_dm), len(results_dm))
    col = next(v for u, t, v in DMS if u == uids[2] and v and any(isinstance(c, B.ColourSelect) for c in v.children))
    sel = next(c for c in col.children if isinstance(c, B.ColourSelect))
    sel.item._values = ["WUB"] if hasattr(sel.item, "_values") else None
    sel.item._selected_values = ["WUB"]
    i = inter(uids[2])
    await sel.callback(i)
    assert b.store.entrants(pid)[[e["user_id"] for e in b.store.entrants(pid)].index(uids[2])]["colours"] == "WUB"
    rows = tournament.standings(uids, [dict(m) for m in b.store.matches(pid)])
    assert rows[0]["mw"] == 3 or rows[0]["points"] >= rows[1]["points"]
    assert any(t == "coordination" and c and "won **Early Pod**" in c for t, c, _ in sent)
    print("Swiss:", [(x["place"], x["player"], f"{x['mw']}-{x['ml']}", round(x["omw"], 2)) for x in rows])

    # 7 players: one bye a round, never twice to the same player
    pid7, u7 = await run_event(b, rng, cards, 7, "swiss", 1797970000, "Late Pod", upload="none")
    byes = [m["a"] for m in b.store.matches(pid7) if m["b"] is None]
    assert len(byes) == 3 and len(set(byes)) == 3, byes
    assert [d[0] for d in DMS if d[1].startswith("📜 Reminder") and "Late Pod" in d[1]] == [u7[0]]   # once more at the end

    pid6, u6 = await run_event(b, rng, cards, 6, "team", 1797980000, "Team Pod", upload="dm")
    ents = b.store.entrants(pid6)
    a = [e["user_id"] for e in ents if e["team"] == 0]
    bb = [e["user_id"] for e in ents if e["team"] == 1]
    sa, sb = tournament.team_score(a, bb, [dict(m) for m in b.store.matches(pid6)])
    assert sa + sb == 9 and len(a) == len(bb) == 3
    print("Team:", sa, "-", sb)

    # an organiser corrects a round-1 result after the event: standings follow
    m = b.store.matches(pid, 1)[0]
    await b.record(inter(1, organiser=True), m["id"], m["b_wins"], m["a_wins"])
    assert b.store.match(m["id"])["a_wins"] == m["b_wins"]

    files = publish.site_data(b.store, cfg, b.set_code)
    idx = json.loads(files["data/index.json"])
    assert len(idx["past"]) == 3 and all(p["slug"] for p in idx["past"])
    assert [p["has_log"] for p in idx["past"]] == [True, False, True], [p["has_log"] for p in idx["past"]]
    pod = json.loads(files[f"data/pods/{idx['past'][-1]['slug']}.json"])
    assert len(pod["players"]) == 8 and all(len(p["picks"]) == 42 for p in pod["players"].values())
    assert pod["players"][str(uids[2])]["colours"] == "WUB"          # the player's own pick beats the log's guess
    assert all("arena" not in json.dumps(v) for v in idx["people"].values())
    print("site files:", sorted(files)[:4], "...", len(files))
    if out:
        for path, text in files.items():
            (out / path).parent.mkdir(parents=True, exist_ok=True)
            (out / path).write_text(text, encoding="utf-8")
        print("wrote site data to", out)
    print("all checks passed")


asyncio.run(main())
