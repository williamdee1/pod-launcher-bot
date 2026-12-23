"""Offline check of the whole flow with stand-in Discord objects: python test_flow.py (no token or network needed)."""
import asyncio
import tempfile
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace as NS

import bot as B
from launcher import Config, PodPlan, launcher_day, next_start, normalise_days, planned_start, render
from store import Store

sent = []

DMS = []


class FakeUser:
    def __init__(self, uid):
        self.id = uid

    async def send(self, content=None, embed=None, view=None, **_):
        DMS.append((self.id, embed.title if embed else content, view))


class Msg:
    def __init__(self, ch, content=None, embed=None, view=None):
        self.id, self.ch, self.content, self.embed, self.view = 1000 + len(sent), ch, content, embed, view
        self.jump_url = f"https://discord.com/channels/1/{ch.id}/{self.id}"

    async def edit(self, embed=None, view=None, **_):
        self.embed, self.view = embed, view

    async def delete(self):
        self.ch.msgs.pop(self.id)


class Chan:
    def __init__(self, cid, name):
        self.id, self.name, self.msgs = cid, name, {}
        self.guild = NS(id=1, roles=[], get_thread=lambda i: THREADS.get(i))
        self.jump_url = f"https://discord.com/channels/1/{cid}"
        self.mention = f"#{name}"

    async def send(self, content=None, embed=None, view=None, **_):
        m = Msg(self, content, embed, view)
        sent.append((self.name, content))
        self.msgs[m.id] = m
        return m

    def get_partial_message(self, mid):
        return self.msgs[mid]

    async def create_thread(self, name, **_):
        t = Chan(500 + len(THREADS), "thread:" + name)
        THREADS[t.id] = t
        return t


THREADS = {}


class Resp:
    def __init__(self):
        self.done, self.edited = False, None

    def is_done(self):
        return self.done

    async def edit_message(self, **kw):
        self.done, self.edited = True, kw

    async def defer(self, **_):
        self.done = True

    async def send_modal(self, modal):
        self.done, self.modal = True, modal

    async def send_message(self, text, **_):
        self.done = True
        sent.append(("ephemeral", text))


def interaction(uid):
    async def follow(text, **_):
        sent.append(("ephemeral", text))
    user = NS(id=uid, mention=f"<@{uid}>", display_name=f"P{uid}", name=f"p{uid}",
              guild_permissions=NS(manage_guild=False), roles=[])
    return NS(user=user, response=Resp(), followup=NS(send=follow), command=None)


async def main():
    tmp = Path(tempfile.mkdtemp())
    cfg = Config(timezone="Europe/London", post_time="09:00", thread_at=5, lobby_minutes=10,
                 pods=[PodPlan("Early Pod", "19:00", "Reality Fracture", "🌅"),
                       PodPlan("Late Pod", "00:30", "Star Trek", "🌙", days="mon,tue")])
    # time maths
    d = datetime(2026, 12, 22).date()
    assert planned_start(cfg, d, "19:00").day == 22 and planned_start(cfg, d, "00:30").day == 23
    t8 = datetime(2026, 12, 22, 8, 0, tzinfo=cfg.tz)
    assert launcher_day(cfg, t8).day == 21 and launcher_day(cfg, t8 + timedelta(hours=2)).day == 22
    assert next_start(cfg, "07:00", t8).day == 23 and next_start(cfg, "20:00", t8).day == 22
    assert not PodPlan("x", "19:00", "f", days="mon,wed").runs_on(d)   # 22 Dec 2026 is a Tuesday

    clock = [datetime(2026, 12, 22, 9, 0, 30, tzinfo=cfg.tz)]
    B.now = lambda: clock[0]
    b = B.PodBot.__new__(B.PodBot)                 # no network: skip discord.Client's own setup
    b.cfg, b.store = cfg, Store(tmp / "t.db")
    b.locks, b.dirty, b.summaries, b.set_codes = {}, set(), {}, {}
    ch = Chan(1, "pod-draft-coordination")
    chans = {1: ch}
    b.get_channel = lambda i: chans.get(i) or THREADS.get(i)
    b.get_user = FakeUser
    b.store.set("channel_id", 1)
    b.icons = {"reality fracture": "<:set_fra:111>", "star trek": "<:set_trk:222>"}   # as if made already
    async def no_lookup(formats):
        b.icons.update({f.lower(): "" for f in formats if f.lower() not in b.icons})
    b.ensure_icons = no_lookup
    for p in cfg.pods:                               # what PodBot.__init__ seeds from config.toml
        b.store.add_plan(p.name, p.emoji, p.time, p.format, p.role, normalise_days(p.days))

    await b._tick()                                  # 09:00:30 -> today's launcher goes up
    L = b.store.launcher_for("2026-12-22")
    pods = b.store.pods(L["id"])
    assert [p["name"] for p in pods] == ["Early Pod", "Late Pod"], pods
    early = pods[0]["id"]
    msg = ch.msgs[L["message_id"]]
    assert len(msg.view.children) == 5              # 2 pods + Leave + Link + Notifications
    assert str(msg.view.children[0].item.emoji) == "<:set_fra:111>" and "<:set_trk:222> **Star Trek**" in msg.embed.description

    sc, pc = B.ScheduleCommands(b), B.PodCommands(b)
    await sc.add.callback(sc, interaction(1), name="Bonus Pod", start="21:00", format="Final Fantasy", days="weekdays")
    assert "on today's launcher too" in sent[-1][1] and len(msg.view.children) == 6
    await sc.edit.callback(sc, interaction(1), name="early pod", start="19:30", today=False)
    assert b.store.plan("Early Pod")["time"] == "19:30" and "Today's pod is unchanged" in sent[-1][1]
    assert b.open_pod("Early Pod")["start_ts"] == planned_start(cfg, d, "19:00").timestamp()
    await sc.edit.callback(sc, interaction(1), name="Late Pod", format="Final Fantasy")   # today's follows
    assert b.open_pod("Late Pod")["fmt"] == "Final Fantasy" and "changed too" in sent[-1][1], sent[-3:]
    await sc.remove.callback(sc, interaction(1), name="Late Pod")
    assert b.store.plan("Late Pod") is None and b.open_pod("Late Pod") is not None
    await pc.edit.callback(pc, interaction(2), name="Bonus Pod", format="Reality Fracture")
    assert sent[-1][1] == "Only its creator or an organiser can change it." or b.open_pod("Bonus Pod")["fmt"] == "Reality Fracture"
    await pc.edit.callback(pc, interaction(1), name="Bonus Pod", start="21:15")
    assert b.open_pod("Bonus Pod")["start_ts"] == planned_start(cfg, d, "21:15").timestamp()
    assert normalise_days("Weekends") == "sat,sun" and normalise_days("mon tue,wed thu fri sat sun") == "daily"
    cfg.organiser_role = "Organiser"                 # with a role set, others can't change the schedule
    i = interaction(3); i.command = NS(name="add")
    assert not await sc.interaction_check(i)
    i.user.roles = [NS(name="Organiser")]
    assert await sc.interaction_check(i)
    cfg.organiser_role = ""

    # signing up without an Arena ID opens the link form; submitting it links them and signs them up
    i = interaction(1)
    await b.toggle(i, early)
    form = i.response.modal
    assert isinstance(form, B.LinkModal) and b.store.players(early) == []
    form.arena._value = "Not an ID"
    j = interaction(1)
    await form.on_submit(j)
    assert "doesn't look like an Arena ID" in sent[-1][1] and not b.linked(1)
    form.arena._value, form.draftmancer._value = "Sam #12345", ""
    j = interaction(1)
    await form.on_submit(j)
    assert b.store.profile(1)["arena"] == "Sam#12345" and b.store.players(early) == [1]
    assert "Linked" in sent[-1][1] and "You're in" in sent[-1][1]
    await b.toggle(interaction(1), early)                     # leave again, to run the rest as before
    for uid in range(2, 6):
        b.store.set_profile(uid, arena=f"P{uid}#{10000 + uid}")
    cfg.require_arena = False                       # and someone with no ID can still join when it's off: flagged
    i7 = interaction(7)
    await b.toggle(i7, early)
    assert "Link your Arena ID" in sent[-1][1]
    emb = i7.response.edited["embed"]
    assert "⚠️" in [f for f in emb.fields if "Early" in f.name][0].value and "No Arena ID linked" in emb.fields[-1].value
    await b.toggle(interaction(7), early)
    cfg.require_arena = True
    for uid in range(1, 6):                          # five sign-ups: the thread opens at the fifth
        await b.toggle(interaction(uid), early)
    assert b.store.pod(early)["thread_id"] in THREADS
    await b.toggle(interaction(6), early)            # a sixth joins the thread
    await b.toggle(interaction(6), early)            # and clicks again to leave
    assert len(b.store.players(early)) == 5

    clock[0] = datetime(2026, 12, 22, 18, 51, tzinfo=cfg.tz)
    await b._tick()                                  # 9 minutes before: the Draftmancer link
    assert any("draftmancer.com/?session=" in (c or "") for _, c in sent)
    clock[0] = datetime(2026, 12, 22, 19, 0, 5, tzinfo=cfg.tz)
    await b._tick()                                  # started: no more sign-ups for it
    r = interaction(9)
    await b.toggle(r, early)
    assert sent[-1] == ("ephemeral", "That pod has already started.")
    assert len(msg.view.children) == 5              # Late Pod and Bonus Pod left

    clock[0] = datetime(2026, 12, 23, 0, 31, tzinfo=cfg.tz)
    await b._tick()                                  # Late Pod never filled; launcher finished
    assert b.store.launcher(L["id"])["done"] == 1 and msg.view is None

    # a day with nothing scheduled: no launcher at all, until someone adds a pod
    for p in b.store.plans():
        b.store.delete_plan(p["id"])
    clock[0] = datetime(2026, 12, 24, 9, 0, 30, tzinfo=cfg.tz)
    n_msgs = len(ch.msgs)
    await b._tick()
    assert b.store.launcher_for("2026-12-24") is None and len(ch.msgs) == n_msgs
    await pc.post.callback(pc, interaction(1))
    assert "nothing to post" in sent[-1][1] and b.store.launcher_for("2026-12-24") is None
    await pc.add.callback(pc, interaction(1), name="Pickup", start="20:00", format="Final Fantasy")
    L2 = b.store.launcher_for("2026-12-24")
    assert L2["message_id"] in ch.msgs and [p["name"] for p in b.store.pods(L2["id"])] == ["Pickup"]
    await pc.cancel.callback(pc, interaction(1), name="Pickup")      # the last pod goes: so does the launcher
    assert L2["message_id"] not in ch.msgs and not b.store.launcher(L2["id"])["message_id"]
    await sc.add.callback(sc, interaction(1), name="Thursday Pod", start="20:00", format="Star Trek", days="thu")
    assert "on today's launcher too" in sent[-1][1]                   # it posts again with the new pod
    mid = b.store.launcher(L2["id"])["message_id"]
    assert mid in ch.msgs and len(ch.msgs[mid].view.children) == 4   # 1 pod + Leave + Link + Notifications
    clock[0] = datetime(2026, 12, 25, 9, 0, 30, tzinfo=cfg.tz)       # Friday: Thursday Pod doesn't run
    await b._tick()
    assert b.store.launcher_for("2026-12-25") is None

    text = render(cfg, d, b.store.pods(L["id"]), {p["id"]: b.store.players(p["id"]) for p in b.store.pods(L["id"])},
                  0)
    print(text["title"])
    for name, value, _ in text["fields"]:
        if name != "​":
            print(" ", name, "|", value.replace("\n", " / "))
    print("\n".join(f"  [{w}] {c}" for w, c in sent if c))
    print("all checks passed")


asyncio.run(main())
