"""Pod Launcher: a Discord bot that posts a daily launcher for Draftmancer pods, takes sign-ups with buttons, opens a
thread for each pod once enough players join, and posts a Draftmancer link there just before the start. After the
draft it runs the matches (Swiss or team pairings, results by button), takes the Draftmancer log, and publishes
everything to the group's site on GitHub Pages.

  python bot.py        (the token comes from the POD_BOT_TOKEN environment variable or token.txt next to this file;
                        GITHUB_TOKEN and GITHUB_REPO turn on the site)

Run /pod here in your coordination channel once; see README.md.
"""
import asyncio
import logging
import os
import random
import re
import time
from datetime import datetime, timezone
from pathlib import Path

import aiohttp
import discord
from discord import app_commands
from discord.ext import tasks

import draftlog
import icons
import publish
import tournament
from launcher import (PodPlan, draftmancer_link, launcher_day, load_config, next_start, normalise_days, parse_hhmm,
                      planned_start, render, session_name)
from store import Store

HERE = Path(__file__).parent
log = logging.getLogger("podbot")


def now():
    return datetime.now(timezone.utc)


class PodBot(discord.Client):
    def __init__(self):
        super().__init__(intents=discord.Intents.default())
        self.cfg = load_config(HERE / "config.toml")
        self.store = Store(os.environ.get("POD_DB") or HERE / "pods.db")   # POD_DB: e.g. /data/pods.db on a host volume
        if not self.store.get("plans_seeded"):          # config.toml's pods are only the starting schedule
            for p in self.cfg.pods:
                self.store.add_plan(p.name, p.emoji, p.time, p.format, p.role, normalise_days(p.days))
            self.store.set("plans_seeded", 1)
        self.tree = app_commands.CommandTree(self)
        self.tree.add_command(PodCommands(self))
        self.tree.add_command(ScheduleCommands(self))
        self.tree.add_command(profile_command)
        self.icons = {}            # format (lower case) -> set icon emoji, "" when the format has none
        self.set_codes = {}        # format (lower case) -> Scryfall set code ("fra")
        self.locks = {}            # pod id -> lock, so two reports can't both pair the next round
        self.dirty, self.summaries, self.site_ready = {"index"}, {}, False
        token, repo = os.environ.get("GITHUB_TOKEN"), os.environ.get("GITHUB_REPO")
        self.github = publish.GitHub(token, repo, os.environ.get("GITHUB_BRANCH", "gh-pages")) if token and repo else None

    async def ensure_icons(self, formats):
        """Give each format its set's symbol as an application emoji (made once, reused after restarts)."""
        todo = {f.strip().lower() for f in formats} - set(self.icons)
        if not todo:
            return
        try:
            mine = {e.name: e for e in await self.fetch_application_emojis()}
            async with aiohttp.ClientSession() as session:
                for f in todo:
                    got = await icons.set_icon(session, f)
                    if got is None:
                        self.icons[f] = ""
                        continue
                    code, png = got
                    self.set_codes[f] = code
                    name = f"set_{code}"
                    if name not in mine:
                        mine[name] = await self.create_application_emoji(name=name, image=png)
                    self.icons[f] = str(mine[name])
        except Exception:                          # Scryfall or Discord down: try again next time
            log.exception("set icons failed for %s", todo)

    def icon(self, fmt):
        got = self.icons.get(fmt.strip().lower())
        return got or ("🧊" if "cube" in fmt.lower() else None)

    def set_code(self, fmt):
        return self.set_codes.get(fmt.strip().lower(), "")

    async def setup_hook(self):
        self.add_dynamic_items(PodButton, LeaveButton, NotifyButton, StartButton, ReportButton, ColourSelect, HostButton, LinkButton)
        self.tick.start()
        self.publisher.start()
        asyncio.create_task(self.load_sets())

    async def load_sets(self):
        """Scryfall's set list, for format suggestions (autocomplete has to answer fast, so it's fetched ahead)."""
        try:
            await icons.load_sets()
        except Exception:
            log.exception("loading Scryfall's set list failed")

    def seen(self, user):
        """Keep each person's display name for pairings and the site."""
        self.store.seen(user.id, getattr(user, "display_name", None) or user.name)

    def name(self, uid):
        p = self.store.profile(uid)
        return (p and (p["site_name"] or p["display"])) or "Player"

    def is_organiser(self, member):
        """Organisers proper: Manage Server, or the organiser role when one is set (results and other people's
        events need this even when organiser_role is empty and everyone can edit the schedule)."""
        role = self.cfg.organiser_role
        perms = getattr(member, "guild_permissions", None)      # None in DMs: nobody is an organiser there
        return bool(perms and perms.manage_guild) or bool(
            role and any(r.name == role for r in getattr(member, "roles", [])))

    async def dm(self, uid, **kw):
        """A direct message, unless DMs are off (config `dms`, or the person's /profile dms:False)."""
        if not self.cfg.dms:
            return None
        p = self.store.profile(uid)
        if p is not None and p["dms"] == 0:
            return None
        try:
            user = self.get_user(uid) or await self.fetch_user(uid)
            return await user.send(**kw)
        except discord.HTTPException:                           # DMs closed, or Discord hiccup: never fatal
            log.info("couldn't DM %s", uid)
            return None

    def join_name(self, uid):
        """The name someone joins Draftmancer with: their /profile Draftmancer name, else Arena ID, else display."""
        p = self.store.profile(uid)
        return (p and (p["draftmancer"] or p["arena"] or p["display"])) or ""

    def site_pod_link(self, pod, player=None):
        url = self.cfg.site_url.rstrip("/")
        if not url:
            return ""
        slug = publish.ensure_slug(self.store, pod, self.set_code)
        return f"{url}/#pod-{slug}" + (f"--{player}" if player else "")

    def mark(self, pod_id=None):
        """Something changed: republish the index (and this pod's page) on the next publish."""
        self.dirty.add("index")
        if pod_id is not None:
            self.dirty.add(pod_id)
            self.summaries.pop(pod_id, None)

    def site_link(self, pod):
        url = self.cfg.site_url.rstrip("/")
        return f"{url}/#pod-{pod['slug']}" if url and pod["slug"] else ""

    async def on_ready(self):
        for g in self.guilds:                      # guild commands show up at once (global ones can take an hour)
            self.tree.copy_global_to(guild=g)
            await self.tree.sync(guild=g)
        log.info("logged in as %s in %s", self.user, [g.name for g in self.guilds])
        for launcher in self.store.open_launchers():   # picks up icons (and any other look changes) after a deploy
            try:
                await self.refresh(launcher["id"])
            except discord.HTTPException:
                log.exception("refresh failed")

    def plans(self):
        return [PodPlan(p["name"], p["time"], p["fmt"], p["emoji"] or "", p["role"] or "", p["days"])
                for p in self.store.plans()]

    def can_organise(self, member):
        """Who may change the schedule and other people's pods: everyone if organiser_role is empty, else members
        with that role (and server admins)."""
        role = self.cfg.organiser_role
        return (not role or member.guild_permissions.manage_guild
                or any(r.name == role for r in getattr(member, "roles", [])))

    def today_launcher(self):
        """The launcher people are signing up on now (None if there isn't one)."""
        cur = self.store.launcher_for(launcher_day(self.cfg, now()).isoformat())
        return cur or self.store.launcher_for(now().astimezone(self.cfg.tz).date().isoformat())

    def open_pod(self, name):
        pods = [p for l in self.store.open_launchers() for p in self.store.pods(l["id"])
                if not p["closed"] and p["name"].lower() == name.strip().lower()]
        return pods[0] if pods else None

    async def change_pod(self, pod, actor, when=None, fmt=None, name=None, emoji=None):
        """Change a posted pod (start, format, name, emoji) and tell everyone signed up, in its thread if it has one."""
        fields, said = {}, []
        if when is not None:
            fields.update(start_ts=int(when.timestamp()), lobby_sent=0)
            said.append(f"now starts <t:{int(when.timestamp())}:F>")
        if fmt:
            fields["fmt"] = fmt[:60]
            said.append(f"is now **{fmt}**")
        if name:
            fields["name"] = name[:60]
            said.append(f"is now called **{name}**")
        if emoji:
            fields["emoji"] = emoji[:8]
        if not fields:
            return
        self.store.update_pod(pod["id"], **fields)
        self.mark(pod["id"])
        await self.refresh(pod["launcher_id"])
        where = (self.get_channel(pod["thread_id"]) if pod["thread_id"] else None) or self.channel()
        if said and where is not None:
            await where.send(f"✏️ {actor.mention}: **{pod['name']}** " + " and ".join(said) + ". "
                             + " ".join(f"<@{u}>" for u in self.store.players(pod["id"]) if u != actor.id),
                             allowed_mentions=discord.AllowedMentions(users=True))

    # ---- the launcher message --------------------------------------------------------------------------------
    def channel(self):
        cid = self.store.get("channel_id")
        return self.get_channel(int(cid)) if cid else None

    def roles(self, guild):
        return {r.name: r.id for r in guild.roles} if guild else {}

    def embed(self, launcher, guild):
        pods = self.store.pods(launcher["id"])
        players = {p["id"]: self.store.players(p["id"]) for p in pods}
        day = datetime.strptime(launcher["day"], "%Y-%m-%d").date()
        linked = {u for u, p in self.store.profiles().items() if p["arena"]}
        r = render(self.cfg, day, pods, players, time.time(), self.roles(guild), self.icon, linked)
        e = discord.Embed(title=r["title"], description=r["description"], colour=discord.Colour.green())
        for name, value, inline in r["fields"]:
            e.add_field(name=name, value=value, inline=inline)
        return e

    def view(self, launcher):
        v = discord.ui.View(timeout=None)
        open_pods = [p for p in self.store.pods(launcher["id"]) if not p["closed"]]
        for p in open_pods[:20]:
            v.add_item(PodButton(p["id"], p["name"], self.icon(p["fmt"]) or p["emoji"] or None))
        if not open_pods:
            return None
        v.add_item(LeaveButton())
        v.add_item(LinkButton())
        if self.cfg.guide_url:
            v.add_item(discord.ui.Button(label="Guide", emoji="📖", url=self.cfg.guide_url, row=4))
        v.add_item(NotifyButton())
        return v

    async def refresh(self, launcher_id, interaction=None):
        launcher = self.store.launcher(launcher_id)
        ch = self.get_channel(launcher["channel_id"])
        if ch is None:
            return
        if not launcher["message_id"]:             # not posted yet (or taken down when it emptied): post it once
            if self.store.pods(launcher_id):       # there's a pod on it again
                await self.send_launcher(launcher_id, ch)
            return
        if interaction is None:                    # a button press must be answered within 3 s: no icon lookups
            await self.ensure_icons(p["fmt"] for p in self.store.pods(launcher_id))
        kw = {"embed": self.embed(launcher, ch.guild), "view": self.view(launcher)}
        if interaction is not None and not interaction.response.is_done():
            await interaction.response.edit_message(**kw)
        else:
            await ch.get_partial_message(launcher["message_id"]).edit(**kw)

    async def post_launcher(self, day, channel, empty=False):
        """Post the launcher for `day` with its planned pods that haven't started yet (or return the existing one).
        With no pods due it posts nothing and returns None; `empty` makes the launcher anyway, unposted, for a pod
        about to be added (refresh posts it then)."""
        old = self.store.launcher_for(day.isoformat())
        if old:
            return old
        due = [(p, planned_start(self.cfg, day, p.time)) for p in self.plans() if p.runs_on(day)]
        due = [(p, start) for p, start in due if start > now()]
        if not due and not empty:
            return None
        lid = self.store.add_launcher(day.isoformat(), channel.id)
        for p, start in due:
            self.store.add_pod(lid, p.name, p.emoji, p.format, p.role, start.timestamp(),
                               session=session_name(p.name, start))
        if due:
            await self.send_launcher(lid, channel)
        return self.store.launcher(lid)

    async def send_launcher(self, launcher_id, channel):
        await self.ensure_icons(p["fmt"] for p in self.store.pods(launcher_id))
        launcher = self.store.launcher(launcher_id)
        role = discord.utils.get(channel.guild.roles, name=self.cfg.queue_role)
        msg = await channel.send(content=role.mention if role else None, embed=self.embed(launcher, channel.guild),
                                 view=self.view(launcher), allowed_mentions=discord.AllowedMentions(roles=True))
        self.store.set_message(launcher_id, msg.id)

    # ---- sign-ups and threads ----------------------------------------------------------------------------------
    async def changed(self, pod, user, joined):
        """After someone joins or leaves: open the pod's thread at the threshold, keep it posted after that."""
        players = self.store.players(pod["id"])
        ch = self.get_channel(self.store.launcher(pod["launcher_id"])["channel_id"])
        if ch is None:
            return
        thread = ch.guild.get_thread(pod["thread_id"]) if pod["thread_id"] else None
        if thread is None and pod["thread_id"]:
            try:
                thread = await self.fetch_channel(pod["thread_id"])
            except discord.HTTPException:
                thread = None
        if thread is None and len(players) >= self.cfg.thread_at:
            start = datetime.fromtimestamp(pod["start_ts"], self.cfg.tz)
            thread = await ch.create_thread(name=f"{pod['name']} · {start:%a %d %b %H:%M}"[:100],
                                            type=discord.ChannelType.public_thread, auto_archive_duration=1440)
            self.store.update_pod(pod["id"], thread_id=thread.id)
            await thread.send(f"**{pod['name']}** ({pod['fmt']}) has {len(players)} players and starts "
                              f"<t:{pod['start_ts']}:R>. The Draftmancer link comes here {self.cfg.lobby_minutes} "
                              f"minutes before.\n" + " ".join(f"<@{u}>" for u in players),
                              allowed_mentions=discord.AllowedMentions(users=True))
        elif thread is not None:
            verb = "joined" if joined else "left"
            await thread.send(f"{user.mention} {verb} ({len(players)} players)",
                              allowed_mentions=discord.AllowedMentions(users=joined))

    async def toggle(self, interaction, pod_id):
        pod = self.store.pod(pod_id)
        if pod is None or pod["closed"]:
            return await interaction.response.send_message("That pod has already started.", ephemeral=True)
        uid = interaction.user.id
        self.seen(interaction.user)
        self.mark()
        if uid in self.store.players(pod_id):
            self.store.leave(pod_id, uid)
            note, joined = f"You've left **{pod['name']}**.", False
        else:
            if self.cfg.max_players and len(self.store.players(pod_id)) >= self.cfg.max_players:
                return await interaction.response.send_message(f"**{pod['name']}** is full.", ephemeral=True)
            if self.cfg.require_arena and not self.linked(uid):     # link first; the form signs them up after
                return await interaction.response.send_modal(LinkModal(self, uid, join=pod_id))
            self.store.join(pod_id, uid)
            note, joined = f"You're in **{pod['name']}** (<t:{pod['start_ts']}:t>). Click it again to leave.", True
        await self.refresh(pod["launcher_id"], interaction)
        if self.linked(uid):
            await interaction.followup.send(note, ephemeral=True)
        else:                                       # signed up (or left) without an Arena ID: ask for it
            await interaction.followup.send(note + "\n\n" + LINK_WHY, view=link_view(), ephemeral=True)
        await self.changed(self.store.pod(pod_id), interaction.user, joined)

    def linked(self, uid):
        p = self.store.profile(uid)
        return bool(p and p["arena"])

    async def join_after_link(self, interaction, pod_id):
        """Sign someone up once the link form is in (the form opened instead of signing them up)."""
        pod = self.store.pod(pod_id)
        if pod is None or pod["closed"]:
            return "That pod has already started."
        if self.cfg.max_players and len(self.store.players(pod_id)) >= self.cfg.max_players:
            return f"**{pod['name']}** is full."
        if self.store.join(pod_id, interaction.user.id):
            self.mark()
            await self.refresh(pod["launcher_id"])
            await self.changed(self.store.pod(pod_id), interaction.user, True)
        return f"You're in **{pod['name']}** (<t:{pod['start_ts']}:t>). Click it again to leave."

    # ---- the clock ---------------------------------------------------------------------------------------------
    @tasks.loop(seconds=30)
    async def tick(self):
        try:
            await self._tick()
        except Exception:
            log.exception("tick failed")

    @tick.before_loop
    async def _wait(self):
        await self.wait_until_ready()

    async def _tick(self):
        ch, t = self.channel(), now()
        local = t.astimezone(self.cfg.tz)
        today = local.date()
        if (ch is not None and local.time() >= parse_hhmm(self.cfg.post_time)
                and not self.store.launcher_for(today.isoformat())
                and any(p.runs_on(today) and planned_start(self.cfg, today, p.time) > t for p in self.plans())):
            await self.post_launcher(today, ch)
        for launcher in self.store.open_launchers():
            dirty, pods = False, self.store.pods(launcher["id"])
            for p in pods:
                n = len(self.store.players(p["id"]))
                if not p["lobby_sent"] and t.timestamp() >= p["start_ts"] - 60 * self.cfg.lobby_minutes:
                    self.store.update_pod(p["id"], lobby_sent=1)
                    dirty = True
                    if n >= self.cfg.thread_at:
                        await self.lobby(self.store.pod(p["id"]))
                    elif p["thread_id"] and (th := self.get_channel(p["thread_id"])):
                        await th.send(f"⏹️ Only {n} signed up, short of {self.cfg.thread_at}, so this pod won't run.")
                if not p["closed"] and t.timestamp() >= p["start_ts"]:
                    self.store.update_pod(p["id"], closed=1)
                    self.mark(p["id"])
                    dirty = True
            if dirty:
                await self.refresh(launcher["id"])
            if pods and all(p["closed"] for p in self.store.pods(launcher["id"])):
                self.store.finish_launcher(launcher["id"])

    async def lobby(self, pod):
        thread = self.get_channel(pod["thread_id"]) or await self.fetch_channel(pod["thread_id"])
        players = self.store.players(pod["id"])
        view = discord.ui.View(timeout=None)
        view.add_item(HostButton(pod["id"]))
        view.add_item(StartButton(pod["id"]))
        await thread.send(f"🟢 **{pod['name']}** starts <t:{pod['start_ts']}:R>. Draftmancer lobby: "
                          f"{draftmancer_link(pod['session'])}\nThe first one in is the host: set the format to "
                          f"**{pod['fmt']}** in the session settings, press **I'm hosting** here, then start once "
                          f"everyone is in ({len(players)} signed up).\nWhen the draft is over and decks are built, "
                          f"press **Start matches** for round 1 pairings. The host then gets a DM about saving the "
                          f"draft log for the site.\n"
                          + " ".join(f"<@{u}>" for u in players),
                          view=view, allowed_mentions=discord.AllowedMentions(users=True))
        for u in players:                       # each player's own link joins Draftmancer under their name
            nm = self.join_name(u)
            e = discord.Embed(title="🔔 Pod draft lobby open", colour=discord.Colour.green(), description=(
                f"✅ You signed up for **{pod['name']}** ({pod['fmt']}), starting <t:{pod['start_ts']}:R>.\n\n"
                f"➡️ **[Open this Draftmancer link]({draftmancer_link(pod['session'], nm)})** to join the draft"
                + (f" as **{nm}**" if nm else "") + f"\n\nThe pod's thread: {thread.jump_url}"
                + ("" if self.linked(u) else "\n\n" + LINK_WHY)))
            e.set_footer(text="Turn these DMs off with /profile dms:False.")
            await self.dm(u, embed=e, **({} if self.linked(u) else {"view": link_view()}))

    # ---- the event: pairings and results ------------------------------------------------------------------------
    async def thread_of(self, pod):
        if not pod["thread_id"]:
            return None
        th = self.get_channel(pod["thread_id"])
        if th is None:
            try:
                th = await self.fetch_channel(pod["thread_id"])
            except discord.HTTPException:
                return None
        return th

    def seats_from_log(self, pod, players):
        """{user: Draftmancer seat} when the pod's log is in and names match."""
        raw = self.store.log(pod["id"])
        if not raw:
            return {}
        try:
            lg = draftlog.parse(raw)
        except ValueError:
            return {}
        found, _ = draftlog.match_players(lg, players, self.store.profiles())
        seat = {pl["draftmancer"]: pl["seat"] for pl in lg["players"]}
        return {uid: seat[n] for n, uid in found.items()}

    def total_rounds(self, pod):
        ents = [e for e in self.store.entrants(pod["id"])]
        if pod["pairing"] == "team":
            return min(self.cfg.rounds, max(1, len(ents) // 2))
        return 1 if len(ents) <= 2 else self.cfg.rounds

    async def start_event(self, interaction, pod, kind):
        """Take the players who signed up (minus anyone dropped), seat them, and pair round 1."""
        if pod["stage"]:
            return await interaction.response.send_message("Matches have already started for this pod.",
                                                           ephemeral=True)
        players = self.store.players(pod["id"])
        if len(players) < 2:
            return await interaction.response.send_message("Fewer than 2 players are signed up.", ephemeral=True)
        await interaction.response.send_message(f"Starting **{pod['name']}** ({'team draft' if kind == 'team' else 'Swiss'}).",
                                                ephemeral=True)
        seats = self.seats_from_log(pod, players)
        order = sorted(players, key=lambda u: seats.get(u, 99))
        teams = tournament.teams_from_seats(order, seats) if kind == "team" else None
        for i, uid in enumerate(order):
            team = None if teams is None else (0 if uid in teams[0] else 1)
            self.store.add_entrant(pod["id"], uid, seats.get(uid, i), team)
        self.store.update_pod(pod["id"], stage="playing", pairing=kind, round=0)
        self.mark(pod["id"])
        await self.pair_next(self.store.pod(pod["id"]))
        await self.ask_for_log(self.store.pod(pod["id"]), fallback=interaction.user)

    async def pair_next(self, pod):
        r = pod["round"] + 1
        ents = self.store.entrants(pod["id"])
        active = [e["user_id"] for e in ents if not e["dropped"]]
        done = [dict(m) for m in self.store.matches(pod["id"])]
        if pod["pairing"] == "team":
            a = [e["user_id"] for e in ents if e["team"] == 0 and not e["dropped"]]
            b = [e["user_id"] for e in ents if e["team"] == 1 and not e["dropped"]]
            pairs = tournament.team_round(a, b, r)
        else:
            seats = {e["user_id"]: e["seat"] for e in ents if e["seat"] is not None}
            pairs = tournament.swiss(active, done, r, seats if r == 1 else None, random.Random(pod["id"] * 100 + r))
        for x, y in pairs:
            self.store.add_match(pod["id"], r, x, y, *((2, 0) if y is None else (None, None)))
        self.store.update_pod(pod["id"], round=r)
        pod = self.store.pod(pod["id"])
        th = await self.thread_of(pod)
        ms = self.store.matches(pod["id"], r)
        jump = ""
        if th is not None:
            msg = await th.send(" ".join(f"<@{u}>" for m in ms for u in (m["a"], m["b"]) if u),
                                embed=self.round_embed(pod, r), view=self.round_view(pod, r),
                                allowed_mentions=discord.AllowedMentions(users=True))
            self.store.set_round_message(pod["id"], r, msg.id)
            jump = msg.jump_url
        self.mark(pod["id"])
        total = self.total_rounds(pod)
        for m in ms:                            # each player's pairing by DM, with the report button
            for me, opp in ((m["a"], m["b"]), (m["b"], m["a"])):
                if me is None:
                    continue
                v = discord.ui.View(timeout=None)
                if opp is None:
                    text = "🛌 You have a bye this round. It counts as a 2–0 win."
                else:
                    text = (f"⚔️ **Opponent: {self.name(opp)}**\n" + (f"`{self.store.profile(opp)['arena']}`"
                            if self.arena(opp) else "No Arena ID set yet: ask them in the thread") +
                            "\n\nChallenge them on Arena (Limited Tournament Match, best of three), then report "
                            "the result with the button below.")
                    v.add_item(ReportButton(m["id"], "Report result"))
                if jump:
                    text += f"\n[View pairings]({jump})"
                if r == 1:
                    v.add_item(ColourSelect(pod["id"]))
                    text += "\n\nWhat colours is your deck? Pick them below for the site."
                if not self.linked(me):
                    v.add_item(LinkButton())
                    text += "\n\n⚠️ Your opponents can't see your Arena ID yet: press **🔗 Link Arena ID**."
                await self.dm(me, embed=discord.Embed(title=f"{pod['name']} · Round {r} of {total}",
                                                      description=text, colour=discord.Colour.blurple()), view=v)

    def arena(self, uid):
        p = self.store.profile(uid)
        return f" `{p['arena']}`" if p and p["arena"] else ""

    def arena_or_flag(self, uid):
        return self.arena(uid) or " ⚠️ *no Arena ID*"

    def round_embed(self, pod, r):
        lines = []
        for m in self.store.matches(pod["id"], r):
            if m["b"] is None:
                lines.append(f"🛌 <@{m['a']}> has a bye")
            elif m["a_wins"] is None:
                lines.append(f"⚔️ <@{m['a']}>{self.arena_or_flag(m['a'])} vs <@{m['b']}>{self.arena_or_flag(m['b'])}")
            else:
                lines.append(f"✅ <@{m['a']}> **{m['a_wins']}–{m['b_wins']}** <@{m['b']}>")
        total = self.total_rounds(pod)
        e = discord.Embed(title=f"Round {r} of {total} · {pod['name']}", description="\n".join(lines),
                          colour=discord.Colour.blurple())
        e.set_footer(text="Challenge your opponent on Arena (Limited Tournament Match, best of three), then press "
                          "your match below to report it.")
        return e

    def round_view(self, pod, r):
        v = discord.ui.View(timeout=None)
        for m in self.store.matches(pod["id"], r):
            if m["b"] is not None:
                v.add_item(ReportButton(m["id"], self.match_label(m), m["a_wins"] is not None))
        return v

    def match_label(self, m):
        a, b = self.name(m["a"])[:30], self.name(m["b"])[:30]
        return f"{a} vs {b}" if m["a_wins"] is None else f"{a} {m['a_wins']}–{m['b_wins']} {b}"

    async def record(self, interaction, match_id, aw, bw):
        """A result: save it, update the round's message, and pair the next round once every match is in."""
        m = self.store.match(match_id)
        pod = self.store.pod(m["pod_id"])
        lock = self.locks.setdefault(pod["id"], asyncio.Lock())
        async with lock:
            if pod["stage"] == "playing" and m["round"] < pod["round"] and not self.is_organiser(interaction.user):
                return await interaction.response.edit_message(
                    content="That round is over; ask an organiser to correct it.", view=None)
            again = m["a_wins"] is not None
            self.store.report(match_id, aw, bw, interaction.user.id)
            m = self.store.match(match_id)
            await interaction.response.edit_message(content=f"Saved: {self.match_label(m)}.", view=None)
            th = await self.thread_of(pod)
            jump = ""
            if th is not None:
                mid = self.store.round_message(pod["id"], m["round"])
                if mid:
                    await th.get_partial_message(mid).edit(embed=self.round_embed(pod, m["round"]),
                                                           view=self.round_view(pod, m["round"]))
                    jump = f"https://discord.com/channels/{th.guild.id}/{th.id}/{mid}"
                await th.send(f"📝 {self.match_label(m)} (reported by {interaction.user.mention})",
                              allowed_mentions=discord.AllowedMentions.none())
            self.mark(pod["id"])
            for me, opp, w, l in ((m["a"], m["b"], aw, bw), (m["b"], m["a"], bw, aw)):
                verdict = "✅ You won" if w > l else "▫️ You lost" if w < l else "➖ You drew"
                text = (f"⚔️ **Opponent: {self.name(opp)}**" + (f"\n`{self.store.profile(opp)['arena']}`"
                        if self.arena(opp) else "") + f"\n{verdict} {w}–{l}")
                if jump:
                    text += f"\n[View pairings]({jump})"
                link = self.site_pod_link(pod, opp)
                if link:
                    text += (f"\n🃏 [{self.name(opp)}'s deck]({link})" if self.store.log(pod["id"])
                             else f"\n🌐 [The pod on the site]({link})")
                await self.dm(me, embed=discord.Embed(
                    title=f"{pod['name']} · Round {m['round']} {'corrected' if again else 'reported'}",
                    description=text, colour=discord.Colour.green() if w > l else discord.Colour.dark_grey()))
            pod = self.store.pod(pod["id"])
            current = self.store.matches(pod["id"], pod["round"])
            if pod["stage"] == "playing" and all(x["a_wins"] is not None for x in current):
                if pod["round"] < self.total_rounds(pod):
                    await self.pair_next(pod)
                else:
                    await self.finish(pod)
            elif pod["stage"] == "finished":
                await self.post_standings(pod, final=True, edit_only=True)

    def standings_embed(self, pod, final):
        ents = self.store.entrants(pod["id"])
        ms = [dict(m) for m in self.store.matches(pod["id"])]
        rows = tournament.standings([e["user_id"] for e in ents], ms)
        medal = {1: "🥇", 2: "🥈", 3: "🥉"}
        lines = [f"{medal.get(x['place'], f'{x['place']}.')} <@{x['player']}> **{x['mw']}–{x['ml']}"
                 f"{'–' + str(x['md']) if x['md'] else ''}** ({x['gw']}–{x['gl']} games)" for x in rows]
        if pod["pairing"] == "team":
            a = [e["user_id"] for e in ents if e["team"] == 0]
            b = [e["user_id"] for e in ents if e["team"] == 1]
            sa, sb = tournament.team_score(a, b, ms)
            lines.insert(0, f"**Team {' '.join(f'<@{u}>' for u in a)} {sa}–{sb} Team {' '.join(f'<@{u}>' for u in b)}**\n")
        e = discord.Embed(title=f"{'🏆 Final standings' if final else 'Standings'} · {pod['name']}",
                          description="\n".join(lines), colour=discord.Colour.gold())
        link = self.site_link(pod)
        if link:
            e.add_field(name="​", value=f"[Decks, picks and results on the site]({link})", inline=False)
        return e

    async def finish(self, pod):
        self.store.update_pod(pod["id"], stage="finished")
        pod = self.store.pod(pod["id"])
        self.mark(pod["id"])
        await self.post_standings(pod, final=True)
        await self.ask_for_log(pod, reminder=True)

    # ---- the draft log ---------------------------------------------------------------------------------------------
    async def ask_for_log(self, pod, fallback=None, reminder=False):
        """DM the host how to put the draft on the site: once when the draft ends (matches start), once more when the
        pod finishes if it still isn't in. Without a host claimed, the DM goes to whoever started the matches."""
        key = f"logdm{'2' if reminder else ''}:{pod['id']}"
        if self.store.log(pod["id"]) or self.store.get(key):
            return
        first = self.store.get(f"logdm:{pod['id']}")             # who got the first DM (the reminder goes there too)
        host = pod["host"] or (fallback.id if fallback else None) or (int(first) if first else None) or pod["created_by"]
        if not host:
            return
        self.store.set(key, host)
        guess = "" if pod["host"] else ("You started the matches, so I'm guessing you hosted the Draftmancer table. "
                                         "If not, please forward this to whoever did.\n\n")
        e = discord.Embed(
            title=f"📜 {'Reminder: ' if reminder else ''}save the {pod['name']} draft for the site",
            colour=discord.Colour.gold(), description=guess + (
                "1. Once everyone has built their deck in Draftmancer, open **Game Logs** in Draftmancer.\n"
                f"2. Find this draft ({pod['fmt']}) and press **Download**. You get a file called `DraftLog_….txt`.\n"
                "3. **Drop that file here**, in this DM, or attach it with `/pod log` in the pod's thread.\n\n"
                "Everyone's picks and decks then go on the site, next to the results."))
        link = self.site_pod_link(pod) if self.cfg.site_url else ""
        if link:
            e.add_field(name="\u200b", value=f"[The pod on the site]({link})", inline=False)
        sent = await self.dm(host, embed=e)
        if sent is None and reminder:                     # DMs off or closed: say it in the thread instead
            th = await self.thread_of(pod)
            if th is not None:
                await th.send(f"📜 <@{host}>, the draft log isn't in yet: Draftmancer **Game Logs > Download**, "
                              f"then `/pod log` here.", allowed_mentions=discord.AllowedMentions(users=True))

    async def save_log(self, pod, raw, user):
        """Store a Draftmancer log for the pod and say how it went (raises ValueError if it isn't one)."""
        lg = draftlog.parse(raw)
        self.store.set_log(pod["id"], raw, user.id)
        players = [e["user_id"] for e in self.store.entrants(pod["id"])] or self.store.players(pod["id"])
        found, missing = draftlog.match_players(lg, players, self.store.profiles())
        decks = sum(1 for pl in lg["players"] if pl["main"])
        note = (f"Saved the draft log for **{pod['name']}**: {len(lg['players'])} drafters, {decks} with a deck built "
                f"in Draftmancer.")
        if missing:
            note += (f"\nI couldn't tell who these Draftmancer names are: {', '.join(missing)}. Each of them can run "
                     f"`/profile draftmancer:<name>` and the site will pick it up.")
        link = self.site_pod_link(pod) if self.cfg.site_url else ""
        if link:
            note += f"\nIt'll be on the site in a few minutes: {link}"
        self.mark(pod["id"])
        th = await self.thread_of(pod)
        if th is not None:
            await th.send(f"📜 {user.mention} added the draft log.", allowed_mentions=discord.AllowedMentions.none())
        return note

    async def on_message(self, message):
        """A draft log dropped into a DM with the bot: attach it to the sender's latest pod that needs one."""
        if message.author.bot or message.guild is not None or not message.attachments:
            return
        f = next((a for a in message.attachments if a.filename.lower().endswith((".txt", ".json"))), None)
        if f is None:
            return
        uid, cutoff = message.author.id, time.time() - 3 * 86400
        mine = [p for p in self.store.all_pods() if p["closed"] and p["start_ts"] >= cutoff
                and (p["host"] == uid or uid in self.store.players(p["id"]))]
        if not mine:
            return await message.reply("I couldn't find a pod of yours from the last three days to attach this to. "
                                       "You can use `/pod log` in the pod's thread instead.")
        pod = max([p for p in mine if not self.store.log(p["id"])] or mine,
                  key=lambda p: (p["host"] == uid, p["start_ts"]))
        if f.size > draftlog.MAX_BYTES:
            return await message.reply("That file is too big for a draft log.")
        try:
            note = await self.save_log(pod, (await f.read()).decode("utf-8", "replace"), message.author)
        except ValueError as e:
            return await message.reply(str(e))
        await message.reply(note)

    async def post_standings(self, pod, final, edit_only=False):
        th = await self.thread_of(pod)
        if th is None:
            return
        mid = self.store.get(f"standings:{pod['id']}")
        if mid:
            try:
                return await th.get_partial_message(int(mid)).edit(embed=self.standings_embed(pod, final))
            except discord.HTTPException:
                pass
        if edit_only:
            return
        msg = await th.send(embed=self.standings_embed(pod, final))
        self.store.set(f"standings:{pod['id']}", msg.id)
        ents = self.store.entrants(pod["id"])
        rows = tournament.standings([e["user_id"] for e in ents], [dict(m) for m in self.store.matches(pod["id"])])
        ch = self.channel()
        if ch is not None and rows and pod["pairing"] != "team":
            w = rows[0]
            await ch.send(f"🏆 <@{w['player']}> won **{pod['name']}** ({pod['fmt']}) {w['mw']}–{w['ml']}. "
                          f"Standings in {th.mention}.", allowed_mentions=discord.AllowedMentions.none())

    # ---- the site --------------------------------------------------------------------------------------------------
    @tasks.loop(seconds=60)
    async def publisher(self):
        if self.github is None or (self.site_ready and not self.dirty):
            return
        todo, self.dirty = self.dirty, set()
        try:
            full = not self.site_ready
            files = publish.site_data(self.store, self.cfg, self.set_code,
                                      only=None if full else {x for x in todo if x != "index"}, cache=self.summaries)
            if full:
                files.update(publish.site_files(HERE / "docs"))
            sha = await self.github.commit(files, "Update pods" if not full else "Publish the site")
            self.site_ready = True
            if sha:
                log.info("published %d files (%s)", len(files), sha[:7])
        except Exception:
            self.dirty |= todo
            log.exception("publishing the site failed")

    @publisher.before_loop
    async def _wait_publish(self):
        await self.wait_until_ready()
        # icons first, so pod pages get their set codes
        await self.ensure_icons({p["fmt"] for p in self.store.all_pods()} | {p.format for p in self.plans()})


# ---- buttons (dynamic items keep working after a restart) -----------------------------------------------------
class PodButton(discord.ui.DynamicItem[discord.ui.Button], template=r"pod:join:(?P<pod>\d+)"):
    def __init__(self, pod_id, label="Pod", emoji=None):
        super().__init__(discord.ui.Button(label=label[:80], emoji=emoji, style=discord.ButtonStyle.success,
                                           custom_id=f"pod:join:{pod_id}"))
        self.pod_id = pod_id

    @classmethod
    async def from_custom_id(cls, interaction, item, match):
        return cls(int(match["pod"]))

    async def callback(self, interaction):
        await interaction.client.toggle(interaction, self.pod_id)


class LeaveButton(discord.ui.DynamicItem[discord.ui.Button], template=r"pod:leave"):
    def __init__(self):
        super().__init__(discord.ui.Button(label="Leave", emoji="❌", style=discord.ButtonStyle.secondary,
                                           custom_id="pod:leave", row=4))

    @classmethod
    async def from_custom_id(cls, interaction, item, match):
        return cls()

    async def callback(self, interaction):
        bot, uid = interaction.client, interaction.user.id
        mine = [p for l in bot.store.open_launchers() for p in bot.store.pods(l["id"])
                if not p["closed"] and uid in bot.store.players(p["id"])]
        if not mine:
            return await interaction.response.send_message("You're not signed up for any pod.", ephemeral=True)
        for p in mine:
            bot.store.leave(p["id"], uid)
        await interaction.response.send_message("You've left " + ", ".join(f"**{p['name']}**" for p in mine) + ".",
                                                ephemeral=True)
        for lid in {p["launcher_id"] for p in mine}:
            await bot.refresh(lid)
        for p in mine:
            await bot.changed(bot.store.pod(p["id"]), interaction.user, False)


class NotifyButton(discord.ui.DynamicItem[discord.ui.Button], template=r"pod:notify"):
    def __init__(self):
        super().__init__(discord.ui.Button(label="Notifications", emoji="🔔", style=discord.ButtonStyle.primary,
                                           custom_id="pod:notify", row=4))

    @classmethod
    async def from_custom_id(cls, interaction, item, match):
        return cls()

    async def callback(self, interaction):
        name, guild = interaction.client.cfg.queue_role, interaction.guild
        role = discord.utils.get(guild.roles, name=name)
        try:
            if role is None:
                role = await guild.create_role(name=name, mentionable=True, reason="Pod Launcher notifications")
            if role in interaction.user.roles:
                await interaction.user.remove_roles(role)
                msg = f"You won't be pinged for new launchers any more (removed **{name}**)."
            else:
                await interaction.user.add_roles(role)
                msg = f"You'll be pinged when each day's launcher goes up (added **{name}**)."
        except discord.Forbidden:
            msg = (f"I can't manage the **{name}** role. A server admin needs to give me Manage Roles and put my "
                   f"role above it.")
        await interaction.response.send_message(msg, ephemeral=True)


LINK_WHY = ("⚠️ **Link your Arena ID.** It's required for pods: your opponents need it to challenge you on Arena, and "
            "the bot uses it to sign you into Draftmancer, so your picks and deck match you on the site. Press "
            "**🔗 Link Arena ID** (it's on the launcher too).")
ARENA_ID = re.compile(r"^[^#]{1,40}#\d{4,6}$")


def link_view():
    v = discord.ui.View(timeout=None)
    v.add_item(LinkButton())
    return v


class LinkModal(discord.ui.Modal, title="Link your Arena ID"):
    """Arena ID (required, Name#12345) and Draftmancer name (optional). From a pod button it signs them up after."""
    arena = discord.ui.TextInput(label="Arena ID: Arena > Profile, top left", placeholder="Name#12345",
                                 min_length=3, max_length=46)
    draftmancer = discord.ui.TextInput(label="Draftmancer name, if it isn't your Arena ID", required=False,
                                       max_length=40, placeholder="Leave empty to use your Arena ID")

    def __init__(self, bot, user_id, join=None):
        super().__init__(timeout=600)
        self.bot, self.join = bot, join
        p = bot.store.profile(user_id)                # show what's saved, to correct it
        if p and p["arena"]:
            self.arena.default = p["arena"]
        if p and p["draftmancer"]:
            self.draftmancer.default = p["draftmancer"]

    async def on_submit(self, interaction):
        bot, arena = self.bot, self.arena.value.strip().replace(" #", "#")
        bot.seen(interaction.user)
        if not ARENA_ID.match(arena):
            return await interaction.response.send_message(
                f"**{arena}** doesn't look like an Arena ID. It's your name, a #, and a number, like **Name#12345**: "
                f"in Arena, it's at the top left of your Profile. Press the button to try again.",
                view=link_view(), ephemeral=True)
        fields = {"arena": arena[:46]}
        if self.draftmancer.value.strip():
            fields["draftmancer"] = self.draftmancer.value.strip()[:40]
        bot.store.set_profile(interaction.user.id, **fields)
        bot.mark()
        note = f"🔗 Linked: **{arena}**" + (f" · Draftmancer **{fields['draftmancer']}**" if "draftmancer" in fields else "")
        await interaction.response.defer(ephemeral=True, thinking=True)
        if self.join:
            note += "\n" + await bot.join_after_link(interaction, self.join)
        for launcher in bot.store.open_launchers():          # clear their ⚠️ on the launcher
            if any(interaction.user.id in bot.store.players(p["id"]) for p in bot.store.pods(launcher["id"])):
                await bot.refresh(launcher["id"])
        await interaction.followup.send(note, ephemeral=True)


class LinkButton(discord.ui.DynamicItem[discord.ui.Button], template=r"pr:link"):
    """On the launcher (and in DMs to players without one): opens the Arena ID form."""

    def __init__(self):
        super().__init__(discord.ui.Button(label="Link Arena ID", emoji="🔗", style=discord.ButtonStyle.secondary,
                                           custom_id="pr:link", row=4))

    @classmethod
    async def from_custom_id(cls, interaction, item, match):
        return cls()

    async def callback(self, interaction):
        await interaction.response.send_modal(LinkModal(interaction.client, interaction.user.id))


class HostButton(discord.ui.DynamicItem[discord.ui.Button], template=r"ev:host:(?P<pod>\d+)"):
    """Under the lobby message: whoever opened the Draftmancer table says so, and gets the log DM after the draft."""

    def __init__(self, pod_id):
        super().__init__(discord.ui.Button(label="I'm hosting", emoji="🎩", style=discord.ButtonStyle.secondary,
                                           custom_id=f"ev:host:{pod_id}"))
        self.pod_id = pod_id

    @classmethod
    async def from_custom_id(cls, interaction, item, match):
        return cls(int(match["pod"]))

    async def callback(self, interaction):
        bot = interaction.client
        bot.seen(interaction.user)
        pod = bot.store.pod(self.pod_id)
        if pod is None or interaction.user.id not in bot.store.players(self.pod_id):
            return await interaction.response.send_message("Only the pod's players can host it.", ephemeral=True)
        if pod["host"] == interaction.user.id:
            return await interaction.response.send_message("You're already the host.", ephemeral=True)
        bot.store.update_pod(self.pod_id, host=interaction.user.id)
        await interaction.response.send_message(
            f"🎩 {interaction.user.mention} is hosting the Draftmancer table. After the draft I'll DM them about "
            f"saving the draft log for the site.", allowed_mentions=discord.AllowedMentions.none())


class StartButton(discord.ui.DynamicItem[discord.ui.Button], template=r"ev:start:(?P<pod>\d+)"):
    """Under the lobby message: pairs round 1 once the draft is done (a player in the pod or an organiser)."""

    def __init__(self, pod_id):
        super().__init__(discord.ui.Button(label="Start matches", emoji="⚔️", style=discord.ButtonStyle.primary,
                                           custom_id=f"ev:start:{pod_id}"))
        self.pod_id = pod_id

    @classmethod
    async def from_custom_id(cls, interaction, item, match):
        return cls(int(match["pod"]))

    async def callback(self, interaction):
        await begin(interaction, self.pod_id)


async def begin(interaction, pod_id):
    bot = interaction.client
    bot.seen(interaction.user)
    pod = bot.store.pod(pod_id)
    if pod is None:
        return await interaction.response.send_message("That pod was cancelled.", ephemeral=True)
    if interaction.user.id not in bot.store.players(pod_id) and not bot.is_organiser(interaction.user):
        return await interaction.response.send_message("Only the pod's players (or an organiser) can start it.",
                                                       ephemeral=True)
    if pod["stage"]:
        return await interaction.response.send_message("Matches have already started.", ephemeral=True)
    n = len(bot.store.players(pod_id))
    if n == 6:                                    # 6 players: Swiss or 3 v 3?
        v = discord.ui.View(timeout=300)
        for kind, label in (("swiss", "Swiss (3 rounds)"), ("team", "Team draft (3 v 3)")):
            b = discord.ui.Button(label=label, style=discord.ButtonStyle.primary)

            async def go(i, kind=kind):
                await bot.start_event(i, bot.store.pod(pod_id), kind)
            b.callback = go
            v.add_item(b)
        return await interaction.response.send_message("6 players: how do you want to play?", view=v, ephemeral=True)
    await bot.start_event(interaction, pod, "swiss")


class ReportButton(discord.ui.DynamicItem[discord.ui.Button], template=r"ev:rep:(?P<m>\d+)"):
    """One per match under the round's pairings. The two players (or an organiser) pick the result."""

    def __init__(self, match_id, label="Report", reported=False):
        super().__init__(discord.ui.Button(label=label[:80], custom_id=f"ev:rep:{match_id}",
                                           style=discord.ButtonStyle.secondary if reported
                                           else discord.ButtonStyle.success))
        self.match_id = match_id

    @classmethod
    async def from_custom_id(cls, interaction, item, match):
        return cls(int(match["m"]))

    async def callback(self, interaction):
        bot = interaction.client
        bot.seen(interaction.user)
        m = bot.store.match(self.match_id)
        if m is None:
            return await interaction.response.send_message("That match no longer exists.", ephemeral=True)
        if interaction.user.id not in (m["a"], m["b"]) and not bot.is_organiser(interaction.user):
            return await interaction.response.send_message("Only the two players (or an organiser) can report this "
                                                           "match.", ephemeral=True)
        a, b = bot.name(m["a"])[:30], bot.name(m["b"])[:30]
        v = discord.ui.View(timeout=300)
        for label, aw, bw in ((f"{a} 2–0", 2, 0), (f"{a} 2–1", 2, 1), (f"{b} 2–1", 1, 2), (f"{b} 2–0", 0, 2),
                              ("1–1 draw", 1, 1)):
            btn = discord.ui.Button(label=label[:80], style=discord.ButtonStyle.secondary if aw == bw
                                    else discord.ButtonStyle.primary)

            async def save(i, aw=aw, bw=bw):
                await bot.record(i, self.match_id, aw, bw)
            btn.callback = save
            v.add_item(btn)
        await interaction.response.send_message(f"Result of **{a} vs {b}**:", view=v, ephemeral=True)


COLOURS = [("WU", "Azorius"), ("UB", "Dimir"), ("BR", "Rakdos"), ("RG", "Gruul"), ("WG", "Selesnya"),
           ("WB", "Orzhov"), ("UR", "Izzet"), ("BG", "Golgari"), ("WR", "Boros"), ("UG", "Simic"),
           ("WUB", "Esper"), ("UBR", "Grixis"), ("BRG", "Jund"), ("WRG", "Naya"), ("WUG", "Bant"),
           ("WBG", "Abzan"), ("WUR", "Jeskai"), ("UBG", "Sultai"), ("WBR", "Mardu"), ("URG", "Temur"),
           ("W", "Mono white"), ("U", "Mono blue"), ("B", "Mono black"), ("R", "Mono red"), ("G", "Mono green")]


class ColourSelect(discord.ui.DynamicItem[discord.ui.Select], template=r"ev:col:(?P<pod>\d+)"):
    """In the round 1 DM: the player says what colours their deck is (shown on the site; beats the log's guess)."""

    def __init__(self, pod_id):
        super().__init__(discord.ui.Select(custom_id=f"ev:col:{pod_id}", placeholder="Your deck's colours",
                                           options=[discord.SelectOption(label=f"{n} ({c})", value=c)
                                                    for c, n in COLOURS]))
        self.pod_id = pod_id

    @classmethod
    async def from_custom_id(cls, interaction, item, match):
        return cls(int(match["pod"]))

    async def callback(self, interaction):
        bot, c = interaction.client, self.item.values[0]
        if not bot.store.set_colours(self.pod_id, interaction.user.id, c):
            return await interaction.response.send_message("You're not playing in that pod.", ephemeral=True)
        bot.mark(self.pod_id)
        await interaction.response.send_message(f"Deck colours saved: **{dict(COLOURS)[c]} ({c})**.", ephemeral=True)


HELP = """**Signing up.** Press a pod's button on the daily launcher (again to leave; **Leave** leaves them all). The first time, it asks for your Arena ID (required: opponents need it, and Draftmancer joins under it); **🔗 Link Arena ID** changes it, and a ⚠️ marks anyone without one. A pod's thread opens at {thread_at} players, and {lobby} minutes before the start the bot posts the Draftmancer link there and DMs everyone their own link.
**Drafting.** The first one into Draftmancer is the host: pick the format and start. Build your deck in Draftmancer, then **Export** it to Arena.
**Matches.** When decks are built, press **Start matches** (or `/pod start` in the thread). The bot DMs your opponent and their Arena ID each round. Challenge them on Arena (Limited Tournament Match, best of three), then press your match's button and pick the score. The next round starts when every match is in; after round {rounds} the standings go up.
**After the draft.** Hosts press **I'm hosting** under the lobby message; when matches start the bot DMs them how to save the draft (Draftmancer **Game Logs > Download**, then drop the file into the DM, or `/pod log` in the thread), so picks and decks go on the site.

**Commands**
`/profile arena: draftmancer: name: dms:` · your Arena ID (for pairings), Draftmancer name, site name, DMs on or off
`/pod add` · `/pod edit` · `/pod cancel` · an extra pod today, change one that's posted, call one off
`/pod start` · `/pod drop` · `/pod log` · in a pod's thread: pair round 1, drop out, add the draft log
`/schedule list` · `/schedule add` · `/schedule edit` · `/schedule remove` · the pods posted every day
`/pod here` · `/pod post` · admins: pick the launcher channel, post today's launcher now"""


# ---- slash commands ---------------------------------------------------------------------------------------------
def _choices(names, current):
    return [app_commands.Choice(name=n, value=n) for n in sorted(set(names)) if current.lower() in n.lower()][:25]


async def open_pod_choices(interaction, current: str):
    s = interaction.client.store
    return _choices([p["name"] for l in s.open_launchers() for p in s.pods(l["id"]) if not p["closed"]], current)


async def recent_pod_choices(interaction, current: str):
    """Pods from the last three days, newest first (value: the pod's id)."""
    s, cutoff = interaction.client.store, time.time() - 3 * 86400
    pods = [p for p in s.all_pods() if cutoff <= p["start_ts"] <= time.time() + 3600][::-1]
    out = []
    for p in pods:
        label = f"{p['name']} · {datetime.fromtimestamp(p['start_ts'], interaction.client.cfg.tz):%a %d %b %H:%M}"
        if current.lower() in label.lower():
            out.append(app_commands.Choice(name=label[:100], value=str(p["id"])))
    return out[:25]


async def plan_choices(interaction, current: str):
    return _choices([p["name"] for p in interaction.client.store.plans()], current)


async def format_choices(interaction, current: str):
    """Formats in use first, then every draftable set (newest first; type its name or code, like FIN) and common
    cubes, then whatever is being typed, so a format that isn't listed can still be used."""
    s, q = interaction.client.store, current.strip().lower()
    if icons._sets is None:                        # not loaded yet (or Scryfall was down): try again in the background
        asyncio.create_task(interaction.client.load_sets())
    used = list(dict.fromkeys([p["fmt"] for p in s.plans()] +
                              [p["fmt"] for l in s.open_launchers() for p in s.pods(l["id"])]))
    known = icons.format_names()
    code_hit = [(n, c) for n, c in known if q and c.lower() == q]
    rest = [(n, c) for n, c in known if (n, c) not in code_hit and (not q or q in n.lower() or q in c.lower())]
    rest.sort(key=lambda x: not x[0].lower().startswith(q))          # names starting with it first, else newest
    cands = [(u, u) for u in used if q in u.lower()]
    cands += [(f"{n} · {c}" if c else n, n) for n, c in code_hit + rest]
    if q and not code_hit and not any(n.lower() == q for n, _ in known) and q not in (u.lower() for u in used):
        cands.append((f"{current.strip()} (as typed)", current.strip()))
    out, seen = [], set()
    for label, value in cands:
        if value.lower() not in seen:
            seen.add(value.lower())
            out.append(app_commands.Choice(name=label[:100], value=value[:100]))
    return out[:25]


class PodCommands(app_commands.Group):
    def __init__(self, bot):
        super().__init__(name="pod", description="Draftmancer pod launcher")
        self.bot = bot

    async def interaction_check(self, interaction):
        """/pod here and /pod post need Manage Server (Discord only lets top-level commands set this itself)."""
        if (interaction.command and interaction.command.name in ("here", "post")
                and not interaction.user.guild_permissions.manage_guild):
            await interaction.response.send_message("Only server admins (Manage Server) can do that.", ephemeral=True)
            return False
        return True

    @app_commands.command(description="Use this channel for the daily launcher (admins)")
    async def here(self, interaction: discord.Interaction):
        self.bot.store.set("channel_id", interaction.channel_id)
        await interaction.response.send_message(
            f"The launcher will post here every day at {self.bot.cfg.post_time} ({self.bot.cfg.timezone}). "
            f"Use /pod post to post today's now.", ephemeral=True)

    @app_commands.command(description="Post today's launcher now, if it isn't up yet (admins)")
    async def post(self, interaction: discord.Interaction):
        ch = self.bot.channel()
        if ch is None:
            return await interaction.response.send_message("Run /pod here in the launcher channel first.",
                                                           ephemeral=True)
        day = now().astimezone(self.bot.cfg.tz).date()
        existed = self.bot.store.launcher_for(day.isoformat())
        await interaction.response.defer(ephemeral=True)
        posted = await self.bot.post_launcher(day, ch)
        await interaction.followup.send("Today's launcher is already up." if existed
                                        else f"Posted in {ch.mention}." if posted
                                        else "No pods are scheduled for the rest of today, so there's nothing to post. "
                                             "Add one with /pod add (today only) or /schedule add.", ephemeral=True)

    @app_commands.command(description="Add an extra pod to today's launcher")
    @app_commands.describe(name="e.g. Bonus Pod", start="start time, e.g. 20:30 (server time zone)",
                           format="the set or cube, e.g. Final Fantasy", emoji="optional emoji for its button")
    @app_commands.autocomplete(format=format_choices)
    async def add(self, interaction: discord.Interaction, name: str, start: str, format: str, emoji: str = "⭐"):
        bot = self.bot
        ch = bot.channel()
        if ch is None:
            return await interaction.response.send_message("An admin needs to run /pod here first.", ephemeral=True)
        try:
            when = next_start(bot.cfg, start, now())
        except ValueError as e:
            return await interaction.response.send_message(str(e), ephemeral=True)
        await interaction.response.defer(ephemeral=True)
        current = bot.store.launcher_for(launcher_day(bot.cfg, now()).isoformat())
        launcher = (current if current and not current["done"]
                    else await bot.post_launcher(now().astimezone(bot.cfg.tz).date(), ch, empty=True))
        bot.store.finish_launcher(launcher["id"], done=0)      # a finished launcher of today's opens up again
        pid = bot.store.add_pod(launcher["id"], name[:60], emoji[:8], format[:60], "", when.timestamp(),
                                created_by=interaction.user.id, session=session_name(name, when))
        bot.store.join(pid, interaction.user.id)
        await bot.refresh(launcher["id"])
        await interaction.followup.send(f"Added **{name}** (<t:{int(when.timestamp())}:F>) and signed you up.",
                                        ephemeral=True)
        await ch.send(f"⭐ {interaction.user.mention} added **{name}** ({format}) at <t:{int(when.timestamp())}:t>. "
                      f"Sign up on today's launcher.", allowed_mentions=discord.AllowedMentions.none())

    @app_commands.command(description="Change a pod that's already posted: its time, format, name or emoji")
    @app_commands.describe(name="the pod to change", start="new start time, e.g. 20:30 (server time zone)",
                           format="new set or cube", new_name="new name", emoji="new emoji")
    @app_commands.autocomplete(name=open_pod_choices, format=format_choices)
    async def edit(self, interaction: discord.Interaction, name: str, start: str = None, format: str = None,
                   new_name: str = None, emoji: str = None):
        bot = self.bot
        p = bot.open_pod(name)
        if p is None:
            return await interaction.response.send_message(f"No open pod called {name}.", ephemeral=True)
        if p["created_by"] != interaction.user.id and not bot.can_organise(interaction.user):
            return await interaction.response.send_message("Only its creator or an organiser can change it.",
                                                           ephemeral=True)
        try:
            when = next_start(bot.cfg, start, now()) if start else None
        except ValueError as e:
            return await interaction.response.send_message(str(e), ephemeral=True)
        if not (when or format or new_name or emoji):
            return await interaction.response.send_message("Give a new start, format, name or emoji.", ephemeral=True)
        await interaction.response.send_message(f"Changed **{p['name']}**.", ephemeral=True)
        await bot.change_pod(p, interaction.user, when, format, new_name, emoji)

    @app_commands.command(description="Cancel a pod on today's launcher (its creator or an organiser)")
    @app_commands.describe(name="the pod's name")
    @app_commands.autocomplete(name=open_pod_choices)
    async def cancel(self, interaction: discord.Interaction, name: str):
        bot = self.bot
        p = bot.open_pod(name)
        if p is None:
            return await interaction.response.send_message(f"No open pod called {name}.", ephemeral=True)
        if p["created_by"] != interaction.user.id and not bot.can_organise(interaction.user):
            return await interaction.response.send_message("Only its creator or an organiser can cancel it.",
                                                           ephemeral=True)
        players = bot.store.players(p["id"])
        bot.store.delete_pod(p["id"])
        await interaction.response.send_message(f"Cancelled **{p['name']}**.", ephemeral=True)
        launcher = bot.store.launcher(p["launcher_id"])
        ch = bot.get_channel(launcher["channel_id"])
        if not bot.store.pods(launcher["id"]) and launcher["message_id"] and ch:   # nothing left: take it down
            try:
                await ch.get_partial_message(launcher["message_id"]).delete()
            except discord.HTTPException:
                pass
            bot.store.set_message(launcher["id"], None)
        else:
            await bot.refresh(launcher["id"])
        if p["thread_id"]:
            thread = bot.get_channel(p["thread_id"])
            if thread:
                await thread.send("❌ This pod was cancelled. " + " ".join(f"<@{u}>" for u in players),
                                  allowed_mentions=discord.AllowedMentions(users=True))

    def thread_pod(self, interaction, pod_id=None):
        """The pod a command is about: the given one (from autocomplete), else the thread it's used in."""
        if pod_id and str(pod_id).isdigit():
            return self.bot.store.pod(int(pod_id))
        return self.bot.store.pod_by_thread(interaction.channel_id)

    @app_commands.command(description="How the pods work, and every command")
    async def help(self, interaction: discord.Interaction):
        c = self.bot.cfg
        e = discord.Embed(title="📖 How our pods work", colour=discord.Colour.green(),
                          description=HELP.format(thread_at=c.thread_at, lobby=c.lobby_minutes, rounds=c.rounds))
        links = " · ".join(f"[{t}]({u})" for t, u in (("Guide", c.guide_url), ("Pods site", c.site_url)) if u)
        if links:
            e.add_field(name="​", value=links, inline=False)
        await interaction.response.send_message(embed=e, ephemeral=True)

    @app_commands.command(description="Pair round 1 once the draft is done (in the pod's thread)")
    async def start(self, interaction: discord.Interaction):
        pod = self.thread_pod(interaction)
        if pod is None:
            return await interaction.response.send_message("Use this in the pod's thread.", ephemeral=True)
        await begin(interaction, pod["id"])

    @app_commands.command(description="Attach the Draftmancer draft log so the picks and decks go on the site")
    @app_commands.describe(file="the DraftLog_....txt from Draftmancer's Game Logs > Download",
                           pod="which pod (leave empty in the pod's thread)")
    @app_commands.autocomplete(pod=recent_pod_choices)
    async def log(self, interaction: discord.Interaction, file: discord.Attachment, pod: str = None):
        bot = self.bot
        bot.seen(interaction.user)
        p = self.thread_pod(interaction, pod)
        if p is None:
            return await interaction.response.send_message("Use this in the pod's thread, or pick the pod.",
                                                           ephemeral=True)
        if interaction.user.id not in bot.store.players(p["id"]) and not bot.is_organiser(interaction.user):
            return await interaction.response.send_message("Only the pod's players (or an organiser) can add its log.",
                                                           ephemeral=True)
        if file.size > draftlog.MAX_BYTES:
            return await interaction.response.send_message("That file is too big for a draft log.", ephemeral=True)
        await interaction.response.defer(ephemeral=True)
        try:
            note = await bot.save_log(p, (await file.read()).decode("utf-8", "replace"), interaction.user)
        except ValueError as e:
            return await interaction.followup.send(str(e), ephemeral=True)
        await interaction.followup.send(note, ephemeral=True)

    @app_commands.command(description="Drop out of this pod's matches (or drop a player, for organisers)")
    @app_commands.describe(player="who drops (yourself if empty)")
    async def drop(self, interaction: discord.Interaction, player: discord.Member = None):
        bot = self.bot
        p = self.thread_pod(interaction)
        if p is None:
            return await interaction.response.send_message("Use this in the pod's thread.", ephemeral=True)
        who = player or interaction.user
        if who.id != interaction.user.id and not bot.is_organiser(interaction.user):
            return await interaction.response.send_message("Only organisers can drop someone else.", ephemeral=True)
        if p["stage"] == "playing":
            if not bot.store.drop(p["id"], who.id):
                return await interaction.response.send_message(f"{who.display_name} isn't playing in this pod.",
                                                               ephemeral=True)
            note = "They won't be paired from the next round. Report their current match if it's still open."
        elif not p["stage"]:
            if not bot.store.leave(p["id"], who.id):
                return await interaction.response.send_message(f"{who.display_name} isn't signed up.", ephemeral=True)
            note = "They're off the list for this pod."
        else:
            return await interaction.response.send_message("This pod's matches are over.", ephemeral=True)
        bot.mark(p["id"])
        await interaction.response.send_message(f"🏳️ {who.mention} dropped. {note}",
                                                allowed_mentions=discord.AllowedMentions.none())


@app_commands.command(name="profile", description="Your Arena name (for pairings) and how you appear on the site")
@app_commands.describe(arena="your Arena ID, like Name#12345 (shown to opponents in pairings, never on the site)",
                       draftmancer="the name you use in Draftmancer, if it isn't your Discord or Arena name",
                       name="the name to show on the site (your Discord name if empty)",
                       dms="get the lobby link, pairings and results by DM (default on)")
async def profile_command(interaction: discord.Interaction, arena: str = None, draftmancer: str = None,
                          name: str = None, dms: bool = None):
    bot = interaction.client
    bot.seen(interaction.user)
    if arena and not ARENA_ID.match(arena.strip()):
        return await interaction.response.send_message(
            f"**{arena}** doesn't look like an Arena ID: it's your name, a #, and a number, like **Name#12345** "
            f"(top left of your Profile in Arena).", ephemeral=True)
    fields = {k: v.strip()[:46] for k, v in (("arena", arena), ("draftmancer", draftmancer), ("site_name", name)) if v}
    if dms is not None:
        fields["dms"] = int(dms)
    if fields:
        bot.store.set_profile(interaction.user.id, **fields)
        bot.mark()
        for pod in bot.store.all_pods():               # names on past pages too
            if interaction.user.id in bot.store.players(pod["id"]) and pod["slug"]:
                bot.mark(pod["id"])
    p = bot.store.profile(interaction.user.id)
    await interaction.response.send_message(
        f"{'Saved. ' if fields else ''}Arena: **{p['arena'] or 'not set'}** · Draftmancer: "
        f"**{p['draftmancer'] or 'not set'}** · On the site: **{p['site_name'] or p['display']}** · DMs: "
        f"**{'off' if p['dms'] == 0 else 'on'}**", ephemeral=True)



class ScheduleCommands(app_commands.Group):
    """The pods that go on every launcher. Changes apply from the next launcher; /pod edit changes today's."""

    def __init__(self, bot):
        super().__init__(name="schedule", description="The pods posted every day")
        self.bot = bot

    async def interaction_check(self, interaction):
        if interaction.command and interaction.command.name != "list" and not self.bot.can_organise(interaction.user):
            await interaction.response.send_message(f"Only members with the **{self.bot.cfg.organiser_role}** role "
                                                    f"(or server admins) can change the schedule.", ephemeral=True)
            return False
        return True

    def line(self, p):
        nxt = int(next_start(self.bot.cfg, p["time"], now()).timestamp())
        icon = self.bot.icon(p["fmt"])
        return (f"{p['emoji'] or '🗓️'} **{p['name']}** · <t:{nxt}:t> ({p['time']} {self.bot.cfg.timezone}) · "
                f"{icon + ' ' if icon else ''}{p['fmt']} · {p['days']}")

    @app_commands.command(description="Show the pods posted every day")
    async def list(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        await self.bot.ensure_icons(p["fmt"] for p in self.bot.store.plans())
        text = "\n".join(self.line(p) for p in self.bot.store.plans()) or "No pods scheduled: add one with /schedule add."
        await interaction.followup.send(f"**Daily pods** (the launcher posts at {self.bot.cfg.post_time} "
                                        f"{self.bot.cfg.timezone})\n{text}", ephemeral=True)

    @app_commands.command(description="Add a pod to every launcher (or some days)")
    @app_commands.describe(name="e.g. Early Pod", start="start time, e.g. 19:00 (server time zone)",
                           format="the set or cube, e.g. Reality Fracture",
                           days="daily, weekdays, weekends, or days like mon,wed,fri", emoji="emoji for its button")
    @app_commands.autocomplete(format=format_choices)
    async def add(self, interaction: discord.Interaction, name: str, start: str, format: str, days: str = "daily",
                  emoji: str = "🗓️"):
        bot = self.bot
        try:
            t, days = parse_hhmm(start), normalise_days(days)
        except ValueError as e:
            return await interaction.response.send_message(str(e), ephemeral=True)
        if bot.store.plan(name):
            return await interaction.response.send_message(f"There's already a pod called {name}: use /schedule edit.",
                                                           ephemeral=True)
        plan = PodPlan(name[:60], f"{t:%H:%M}", format[:60], emoji[:8], "", days)
        bot.store.add_plan(plan.name, plan.emoji, plan.time, plan.format, "", plan.days)
        note, cur = "", bot.today_launcher()
        if cur is not None and not bot.open_pod(name):    # still to come today: put it on today's launcher too
            day = datetime.strptime(cur["day"], "%Y-%m-%d").date()
            when = planned_start(bot.cfg, day, plan.time)
            if plan.runs_on(day) and when > now():
                bot.store.finish_launcher(cur["id"], done=0)
                bot.store.add_pod(cur["id"], plan.name, plan.emoji, plan.format, "", when.timestamp(),
                                  created_by=interaction.user.id, session=session_name(plan.name, when))
                await bot.refresh(cur["id"])
                note = " It's on today's launcher too."
        elif cur is None and bot.channel() is not None:      # no launcher today (nothing was on): the clock posts one
            day = now().astimezone(bot.cfg.tz).date()
            if (now().astimezone(bot.cfg.tz).time() >= parse_hhmm(bot.cfg.post_time) and plan.runs_on(day)
                    and planned_start(bot.cfg, day, plan.time) > now()):
                note = " Today's launcher wasn't up (nothing was on), so it posts within a minute with this pod."
        await interaction.response.send_message(f"Added to the schedule: {self.line(bot.store.plan(plan.name))}.{note}",
                                                ephemeral=True)

    @app_commands.command(description="Change a scheduled pod, and today's posted one too unless you say not to")
    @app_commands.describe(name="the scheduled pod", start="new start time, e.g. 19:30 (server time zone)",
                           format="new set or cube", days="daily, weekdays, weekends, or days like mon,wed,fri",
                           emoji="new emoji", new_name="new name",
                           today="also change today's pod if it's posted and hasn't started (default: yes)")
    @app_commands.autocomplete(name=plan_choices, format=format_choices)
    async def edit(self, interaction: discord.Interaction, name: str, start: str = None, format: str = None,
                   days: str = None, emoji: str = None, new_name: str = None, today: bool = True):
        bot = self.bot
        p = bot.store.plan(name)
        if p is None:
            return await interaction.response.send_message(f"No scheduled pod called {name}.", ephemeral=True)
        fields = {}
        try:
            if start:
                fields["time"] = f"{parse_hhmm(start):%H:%M}"
            if days:
                fields["days"] = normalise_days(days)
        except ValueError as e:
            return await interaction.response.send_message(str(e), ephemeral=True)
        if format:
            fields["fmt"] = format[:60]
        if emoji:
            fields["emoji"] = emoji[:8]
        if new_name:
            if bot.store.plan(new_name) and new_name.strip().lower() != p["name"].lower():
                return await interaction.response.send_message(f"There's already a pod called {new_name}.",
                                                               ephemeral=True)
            fields["name"] = new_name[:60]
        if not fields:
            return await interaction.response.send_message("Nothing to change: give a new start, format, days, "
                                                           "emoji or name.", ephemeral=True)
        bot.store.update_plan(p["id"], **fields)
        posted, note = bot.open_pod(p["name"]), ""
        if posted is not None and today:
            when = None
            if "time" in fields:
                day = datetime.strptime(bot.store.launcher(posted["launcher_id"])["day"], "%Y-%m-%d").date()
                when = planned_start(bot.cfg, day, fields["time"])
                if when <= now():
                    when, note = None, " Today's start time is already past, so today's pod keeps its time."
            changed = when or "fmt" in fields or "name" in fields or "emoji" in fields
            if changed:
                await interaction.response.defer(ephemeral=True)
                await bot.change_pod(posted, interaction.user, when, fields.get("fmt"), fields.get("name"),
                                     fields.get("emoji"))
                note = " Today's pod is changed too, and its players have been told." + note
        elif posted is not None:
            note = " Today's pod is unchanged."
        text = (f"Updated: {self.line(bot.store.plan(fields.get('name', p['name'])))}. It applies from the next "
                f"launcher.{note}")
        if interaction.response.is_done():
            await interaction.followup.send(text, ephemeral=True)
        else:
            await interaction.response.send_message(text, ephemeral=True)

    @app_commands.command(description="Stop posting a scheduled pod (from the next launcher)")
    @app_commands.describe(name="the scheduled pod")
    @app_commands.autocomplete(name=plan_choices)
    async def remove(self, interaction: discord.Interaction, name: str):
        p = self.bot.store.plan(name)
        if p is None:
            return await interaction.response.send_message(f"No scheduled pod called {name}.", ephemeral=True)
        self.bot.store.delete_plan(p["id"])
        today = " It's still on today's launcher: use /pod cancel for that." if self.bot.open_pod(p["name"]) else ""
        await interaction.response.send_message(f"Removed **{p['name']}** from the schedule.{today}", ephemeral=True)


def token():
    t = os.environ.get("POD_BOT_TOKEN")
    if not t and (HERE / "token.txt").exists():
        t = (HERE / "token.txt").read_text().strip()
    if not t:
        raise SystemExit("No bot token: set POD_BOT_TOKEN or put it in token.txt next to bot.py (see README.md).")
    return t


if __name__ == "__main__":
    discord.utils.setup_logging(handler=logging.FileHandler(HERE / "pod_bot.log", encoding="utf-8"))
    logging.getLogger().addHandler(logging.StreamHandler())
    PodBot().run(token(), log_handler=None)
