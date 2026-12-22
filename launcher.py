"""Settings, start times and the launcher's text. Nothing here talks to Discord, so it can be tested offline."""
import re
import secrets
import tomllib
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from urllib.parse import quote
from zoneinfo import ZoneInfo

DAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]


@dataclass
class PodPlan:
    name: str
    time: str
    format: str
    emoji: str = ""
    role: str = ""
    days: str = "daily"

    def runs_on(self, day: date):
        return self.days.strip().lower() == "daily" or DAYS[day.weekday()] in re.split(r"[,\s]+", self.days.lower())


@dataclass
class Config:
    timezone: str = "Europe/London"
    post_time: str = "09:00"
    thread_at: int = 5
    max_players: int = 0
    lobby_minutes: int = 10
    queue_role: str = "Pod Draft Queue"
    organiser_role: str = ""
    guide_url: str = ""
    site_url: str = ""
    rounds: int = 3
    dms: bool = True
    require_arena: bool = True
    pods: list = field(default_factory=list)

    @property
    def tz(self):
        return ZoneInfo(self.timezone)


def load_config(path):
    with open(path, "rb") as f:
        raw = tomllib.load(f)
    pods = [PodPlan(**p) for p in raw.pop("pod", [])]
    cfg = Config(**raw, pods=pods)
    for t in [cfg.post_time] + [p.time for p in pods]:
        parse_hhmm(t)
    return cfg


def normalise_days(s):
    """'daily', 'weekdays', 'weekends' or days like 'mon, wed fri' -> 'daily' or 'mon,wed,fri'."""
    s = (s or "daily").strip().lower()
    if s in ("daily", "every day", "all"):
        return "daily"
    groups = {"weekdays": DAYS[:5], "weekends": DAYS[5:]}
    got = set()
    for w in re.split(r"[,\s]+", s):
        if w in groups:
            got.update(groups[w])
        elif w[:3] in DAYS:
            got.add(w[:3])
        elif w:
            raise ValueError(f"'{w}' isn't a day: use daily, weekdays, weekends or days like mon,wed,fri")
    if not got:
        raise ValueError("no days given")
    return "daily" if len(got) == 7 else ",".join(d for d in DAYS if d in got)


def parse_hhmm(s):
    m = re.fullmatch(r"\s*(\d{1,2})[:.](\d{2})\s*", s or "")
    if not m or int(m[1]) > 23 or int(m[2]) > 59:
        raise ValueError(f"'{s}' isn't a time like 19:30")
    return time(int(m[1]), int(m[2]))


def planned_start(cfg, day, hhmm):
    """A daily pod's start on the launcher for `day`: a time earlier than the post time is the next day."""
    t = parse_hhmm(hhmm)
    d = day + timedelta(days=1) if t < parse_hhmm(cfg.post_time) else day
    return datetime.combine(d, t, cfg.tz)


def next_start(cfg, hhmm, now):
    """An extra pod's start: the next time the clock shows `hhmm`."""
    local = now.astimezone(cfg.tz)
    start = datetime.combine(local.date(), parse_hhmm(hhmm), cfg.tz)
    return start if start > local else start + timedelta(days=1)


def launcher_day(cfg, now):
    """The launcher day `now` belongs to: before today's post time it's still yesterday's launcher."""
    local = now.astimezone(cfg.tz)
    return local.date() if local.time() >= parse_hhmm(cfg.post_time) else local.date() - timedelta(days=1)


def session_name(pod_name, start):
    slug = re.sub(r"[^a-z0-9]+", "-", pod_name.lower()).strip("-")[:20] or "pod"
    return f"{slug}-{start:%b%d}-{secrets.token_hex(2)}".lower()


def draftmancer_link(session, user_name=None):
    """The pod's Draftmancer session; with a name, Draftmancer joins under it (its userName link parameter)."""
    link = f"https://draftmancer.com/?session={quote(session)}"
    return link + f"&userName={quote(user_name)}" if user_name else link


def status(cfg, pod, n, now_ts):
    if pod["closed"]:
        return "started" if n >= cfg.thread_at else "unfilled"
    if pod["lobby_sent"]:
        return "lobby" if n >= cfg.thread_at else "unfilled"
    return "open"


def render(cfg, day, pods, players, now_ts, role_ids=None, icon=lambda fmt: None, linked=None):
    """The launcher embed as plain data: {title, description, fields: [(name, value, inline)]}.
    `players` maps pod id -> user ids in sign-up order; `role_ids` maps role name -> id, for mentions;
    `icon(format)` is the format's set icon (an emoji) or None; `linked` is the set of users with an Arena ID
    (the others get a ⚠️; None = don't flag anyone)."""
    role_ids = role_ids or {}
    flag = (lambda u: "" if u in linked else " ⚠️") if linked is not None else (lambda u: "")
    unlinked = linked is not None and any(u not in linked for ids in players.values() for u in ids)
    fmts = list(dict.fromkeys(p["fmt"] for p in pods))
    desc = "**Choose a time and format to draft**"
    if fmts:
        desc += "\n" + "\n".join(f"{icon(f) or '🃏'} **{f}**" for f in fmts)
    fields = []
    for p in pods:
        ids, ts = players.get(p["id"], []), p["start_ts"]
        st = status(cfg, p, len(ids), now_ts)
        role = f"<@&{role_ids[p['role']]}> " if p["role"] in role_ids else ""
        cap = f"/{cfg.max_players}" if cfg.max_players else ""
        sym = icon(p["fmt"])
        lines = [f"<t:{ts}:F>" + (f" · <t:{ts}:R>" if st == "open" else ""),
                 f"{role}{sym + ' ' if sym else ''}**{p['fmt']}** ({len(ids)}{cap})"]
        if st == "lobby":
            lines.append(f"🟢 Lobby open in <#{p['thread_id']}>")
        elif st == "started":
            lines.append(f"✅ Started" + (f" in <#{p['thread_id']}>" if p["thread_id"] else ""))
        elif st == "unfilled":
            lines.append(f"⏹️ Didn't fill ({len(ids)}/{cfg.thread_at})")
        lines += [f"> <@{u}>{flag(u)}" for u in ids] or ["> –"]
        fields.append((f"{p['emoji'] or '🗓️'} {p['name']}", "\n".join(lines)[:1024], True))
        if len(fields) % 3 == 2:                     # two columns: a blank third field after every pair
            fields.append(("​", "​", True))
    if fields and fields[-1][0] == "​":
        fields.pop()
    fields.append(("​", f"▪️ A pod's thread opens at **{cfg.thread_at} players**\n"
                             f"▪️ The Draftmancer link goes in the thread **{cfg.lobby_minutes} minutes before** the start\n"
                             f"◈ Sign up for every pod you would play; click a pod again to leave it"
                             + ("\n⚠️ No Arena ID linked yet: press **🔗 Link Arena ID** so opponents can find you"
                                if unlinked else ""), False))
    return {"title": f"🚀 Daily Pod Launcher · {day:%a %d %b}", "description": desc, "fields": fields}
