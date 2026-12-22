"""Pod Launcher: a Discord bot that posts a daily launcher for Draftmancer pods, takes sign-ups with buttons, opens a
thread for each pod once enough players join, and posts a Draftmancer link there just before the start.

  python bot.py        (the token comes from the POD_BOT_TOKEN environment variable or token.txt next to this file)

Run /pod here in your coordination channel once; see README.md.
"""
import logging
import os
import time
from datetime import datetime, timezone
from pathlib import Path

import discord
from discord import app_commands
from discord.ext import tasks

from launcher import (draftmancer_link, launcher_day, load_config, next_start, parse_hhmm, planned_start, render,
                      session_name)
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
        self.tree = app_commands.CommandTree(self)
        self.tree.add_command(PodCommands(self))

    async def setup_hook(self):
        self.add_dynamic_items(PodButton, LeaveButton, NotifyButton)
        self.tick.start()

    async def on_ready(self):
        for g in self.guilds:                      # guild commands show up at once (global ones can take an hour)
            self.tree.copy_global_to(guild=g)
            await self.tree.sync(guild=g)
        log.info("logged in as %s in %s", self.user, [g.name for g in self.guilds])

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
        r = render(self.cfg, day, pods, players, time.time(), self.roles(guild))
        e = discord.Embed(title=r["title"], description=r["description"], colour=discord.Colour.green())
        for name, value, inline in r["fields"]:
            e.add_field(name=name, value=value, inline=inline)
        return e

    def view(self, launcher):
        v = discord.ui.View(timeout=None)
        open_pods = [p for p in self.store.pods(launcher["id"]) if not p["closed"]]
        for p in open_pods[:20]:
            v.add_item(PodButton(p["id"], p["name"], p["emoji"] or None))
        if not open_pods:
            return None
        v.add_item(LeaveButton())
        if self.cfg.guide_url:
            v.add_item(discord.ui.Button(label="Guide", emoji="📖", url=self.cfg.guide_url, row=4))
        v.add_item(NotifyButton())
        return v

    async def refresh(self, launcher_id, interaction=None):
        launcher = self.store.launcher(launcher_id)
        ch = self.get_channel(launcher["channel_id"])
        if ch is None or not launcher["message_id"]:
            return
        kw = {"embed": self.embed(launcher, ch.guild), "view": self.view(launcher)}
        if interaction is not None and not interaction.response.is_done():
            await interaction.response.edit_message(**kw)
        else:
            await ch.get_partial_message(launcher["message_id"]).edit(**kw)

    async def post_launcher(self, day, channel):
        """Post the launcher for `day` with its planned pods that haven't started yet (or return the existing one)."""
        old = self.store.launcher_for(day.isoformat())
        if old:
            return old
        lid = self.store.add_launcher(day.isoformat(), channel.id)
        for p in self.cfg.pods:
            start = planned_start(self.cfg, day, p.time)
            if not p.runs_on(day) or start <= now():
                continue
            self.store.add_pod(lid, p.name, p.emoji, p.format, p.role, start.timestamp(),
                               session=session_name(p.name, start))
        launcher = self.store.launcher(lid)
        role = discord.utils.get(channel.guild.roles, name=self.cfg.queue_role)
        msg = await channel.send(content=role.mention if role else None, embed=self.embed(launcher, channel.guild),
                                 view=self.view(launcher), allowed_mentions=discord.AllowedMentions(roles=True))
        self.store.set_message(lid, msg.id)
        return self.store.launcher(lid)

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
        if uid in self.store.players(pod_id):
            self.store.leave(pod_id, uid)
            note, joined = f"You've left **{pod['name']}**.", False
        else:
            if self.cfg.max_players and len(self.store.players(pod_id)) >= self.cfg.max_players:
                return await interaction.response.send_message(f"**{pod['name']}** is full.", ephemeral=True)
            self.store.join(pod_id, uid)
            note, joined = f"You're in **{pod['name']}** (<t:{pod['start_ts']}:t>). Click it again to leave.", True
        await self.refresh(pod["launcher_id"], interaction)
        await interaction.followup.send(note, ephemeral=True)
        await self.changed(self.store.pod(pod_id), interaction.user, joined)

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
                and any(p.runs_on(today) and planned_start(self.cfg, today, p.time) > t for p in self.cfg.pods)):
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
                    dirty = True
            if dirty:
                await self.refresh(launcher["id"])
            if pods and all(p["closed"] for p in self.store.pods(launcher["id"])):
                self.store.finish_launcher(launcher["id"])

    async def lobby(self, pod):
        thread = self.get_channel(pod["thread_id"]) or await self.fetch_channel(pod["thread_id"])
        players = self.store.players(pod["id"])
        await thread.send(f"🟢 **{pod['name']}** starts <t:{pod['start_ts']}:R>. Draftmancer lobby: "
                          f"{draftmancer_link(pod['session'])}\nThe first one in is the host: set the format to "
                          f"**{pod['fmt']}** in the session settings, then start once everyone is in "
                          f"({len(players)} signed up).\n" + " ".join(f"<@{u}>" for u in players),
                          allowed_mentions=discord.AllowedMentions(users=True))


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


# ---- slash commands ---------------------------------------------------------------------------------------------
class PodCommands(app_commands.Group):
    def __init__(self, bot):
        super().__init__(name="pod", description="Draftmancer pod launcher")
        self.bot = bot

    async def interaction_check(self, interaction):
        """/pod here and /pod post need Manage Server (Discord only lets top-level commands set this itself)."""
        if interaction.command and interaction.command.name in ("here", "post")                 and not interaction.user.guild_permissions.manage_guild:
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
        await self.bot.post_launcher(day, ch)
        await interaction.followup.send("Today's launcher is already up." if existed else f"Posted in {ch.mention}.",
                                        ephemeral=True)

    @app_commands.command(description="Add an extra pod to today's launcher")
    @app_commands.describe(name="e.g. Bonus Pod", start="start time, e.g. 20:30 (server time zone)",
                           format="the set or cube, e.g. Final Fantasy", emoji="optional emoji for its button")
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
                    else await bot.post_launcher(now().astimezone(bot.cfg.tz).date(), ch))
        bot.store.finish_launcher(launcher["id"], done=0)      # a finished launcher of today's opens up again
        pid = bot.store.add_pod(launcher["id"], name[:60], emoji[:8], format[:60], "", when.timestamp(),
                                created_by=interaction.user.id, session=session_name(name, when))
        bot.store.join(pid, interaction.user.id)
        await bot.refresh(launcher["id"])
        await interaction.followup.send(f"Added **{name}** (<t:{int(when.timestamp())}:F>) and signed you up.",
                                        ephemeral=True)
        await ch.send(f"⭐ {interaction.user.mention} added **{name}** ({format}) at <t:{int(when.timestamp())}:t>. "
                      f"Sign up on today's launcher.", allowed_mentions=discord.AllowedMentions.none())

    @app_commands.command(description="Cancel a pod on today's launcher (the pod's creator or an admin)")
    @app_commands.describe(name="the pod's name")
    async def cancel(self, interaction: discord.Interaction, name: str):
        bot = self.bot
        pods = [p for l in bot.store.open_launchers() for p in bot.store.pods(l["id"])
                if not p["closed"] and p["name"].lower() == name.strip().lower()]
        if not pods:
            return await interaction.response.send_message(f"No open pod called {name}.", ephemeral=True)
        p = pods[0]
        if p["created_by"] != interaction.user.id and not interaction.user.guild_permissions.manage_guild:
            return await interaction.response.send_message("Only its creator or an admin can cancel it.",
                                                           ephemeral=True)
        players = bot.store.players(p["id"])
        bot.store.delete_pod(p["id"])
        await interaction.response.send_message(f"Cancelled **{p['name']}**.", ephemeral=True)
        await bot.refresh(p["launcher_id"])
        if p["thread_id"]:
            thread = bot.get_channel(p["thread_id"])
            if thread:
                await thread.send("❌ This pod was cancelled. " + " ".join(f"<@{u}>" for u in players),
                                  allowed_mentions=discord.AllowedMentions(users=True))

    @cancel.autocomplete("name")
    async def _names(self, interaction, current: str):
        names = {p["name"] for l in self.bot.store.open_launchers() for p in self.bot.store.pods(l["id"])
                 if not p["closed"]}
        return [app_commands.Choice(name=n, value=n) for n in sorted(names) if current.lower() in n.lower()][:25]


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
