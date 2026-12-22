"""The public site's data, and publishing it to GitHub Pages.

site_data(store) builds data/index.json (upcoming and past pods, players) and data/pods/<slug>.json (one per pod
that ran: standings, rounds, decks, picks). GitHub.commit() writes files to the site branch in one commit; the site
itself (docs/ in the bot's folder) goes along with every full publish. Arena names are never published.
"""
import base64
import json
import re
import time
from datetime import datetime, timezone

import aiohttp

import draftlog
import tournament

API = "https://api.github.com"


def slugify(s):
    return re.sub(r"[^a-z0-9]+", "-", (s or "").lower()).strip("-")


def pod_slug(pod, set_code, taken):
    day = datetime.fromtimestamp(pod["start_ts"], timezone.utc)
    base = f"{set_code or slugify(pod['fmt'])[:12]}-{day:%b-%d}-{slugify(pod['name'])}".lower()
    slug, n = base, 2
    while slug in taken:
        slug, n = f"{base}-{n}", n + 1
    return slug


def person(profiles, uid):
    p = profiles.get(uid)
    return (p and (p["site_name"] or p["display"])) or "Player"


def pod_detail(store, pod, profiles, cfg_rounds):
    """Everything on one pod's page."""
    ents = store.entrants(pod["id"])
    players = [e["user_id"] for e in ents] or store.players(pod["id"])
    ms = [dict(m) for m in store.matches(pod["id"])]
    log = None
    raw = store.log(pod["id"])
    if raw:
        try:
            log = draftlog.parse(raw)
        except ValueError:
            log = None
    found, missing = draftlog.match_players(log, players, profiles) if log else ({}, [])
    by_user = {}
    if log:
        for pl in log["players"]:
            key = str(found[pl["draftmancer"]]) if pl["draftmancer"] in found else "dm:" + pl["draftmancer"]
            by_user[key] = pl
    out_players = {}
    chosen = {str(e["user_id"]): e["colours"] for e in ents if e["colours"]}
    for uid in players:
        out_players[str(uid)] = {"name": person(profiles, uid), "dropped": any(e["user_id"] == uid and e["dropped"]
                                                                               for e in ents),
                                 "colours": chosen.get(str(uid), "")}
    for key, pl in by_user.items():
        o = out_players.setdefault(key, {"name": pl["draftmancer"], "dropped": False})
        o.update({"draftmancer": pl["draftmancer"], "seat": pl["seat"], "picks": pl["picks"], "pool": pl["pool"],
                  "main": pl["main"], "side": pl["side"], "lands": pl["lands"],
                  "colours": chosen.get(key) or draftlog.colours(pl["main"] or pl["pool"], log["cards"])})
    teams = None
    if pod["pairing"] == "team":
        a = [str(e["user_id"]) for e in ents if e["team"] == 0]
        b = [str(e["user_id"]) for e in ents if e["team"] == 1]
        sa, sb = tournament.team_score([int(x) for x in a], [int(x) for x in b], ms)
        teams = {"a": a, "b": b, "score": [sa, sb]}
    rows = tournament.standings(players, ms) if ms else []
    return {"slug": pod["slug"], "name": pod["name"], "fmt": pod["fmt"], "start": pod["start_ts"],
            "stage": pod["stage"] or "", "pairing": pod["pairing"] or "", "rounds_planned": cfg_rounds,
            "set": (log["sets"][0] if log and log["sets"] else ""), "team_draft": bool(log and log["team"]),
            "players": out_players, "teams": teams,
            "rounds": [[{"a": str(m["a"]), "b": str(m["b"]) if m["b"] is not None else None,
                         "aw": m["a_wins"], "bw": m["b_wins"]} for m in ms if m["round"] == r]
                       for r in sorted({m["round"] for m in ms})],
            "standings": [{**{k: v for k, v in x.items() if k != "player"}, "player": str(x["player"])} for x in rows],
            "cards": log["cards"] if log else {}, "unmatched": missing}


def ensure_slug(store, pod, set_code=lambda fmt: ""):
    """The pod's address on the site (made the first time it's needed)."""
    pod = store.pod(pod["id"])                     # the caller's row may predate the slug
    if pod["slug"]:
        return pod["slug"]
    taken = {p["slug"] for p in store.all_pods() if p["slug"]}
    slug = pod_slug(pod, set_code(pod["fmt"]), taken)
    store.update_pod(pod["id"], slug=slug)
    return slug


def ran(store, pod, thread_at):
    """Pods that get a page: ones with matches or a log, or that filled and started."""
    return bool(store.matches(pod["id"]) or store.log(pod["id"])
                or (pod["closed"] and len(store.players(pod["id"])) >= thread_at))


def site_data(store, cfg, set_code=lambda fmt: "", only=None, cache=None):
    """{path: text} for data/index.json and the pod pages (all of them, or the pod ids in `only`). `cache` keeps each
    pod's index entry between calls, so unchanged pods aren't rebuilt (their logs can be large)."""
    cache = {} if cache is None else cache
    profiles = store.profiles()
    files, past, upcoming, taken = {}, [], [], {p["slug"] for p in store.all_pods() if p["slug"]}
    for pod in store.all_pods():
        if not pod["closed"]:
            upcoming.append({"name": pod["name"], "fmt": pod["fmt"], "set": set_code(pod["fmt"]),
                             "start": pod["start_ts"], "players": [str(u) for u in store.players(pod["id"])]})
            continue
        if not ran(store, pod, cfg.thread_at):
            continue
        if not pod["slug"]:
            ensure_slug(store, pod, set_code)
            pod = store.pod(pod["id"])
        build = only is None or pod["id"] in only or pod["id"] not in cache
        if build:
            detail = pod_detail(store, pod, profiles, cfg.rounds)
            files[f"data/pods/{pod['slug']}.json"] = json.dumps(detail, ensure_ascii=False, separators=(",", ":"))
            results = {x["player"]: [x["mw"], x["ml"], x["md"], x["gw"], x["gl"], x["place"]]
                       for x in detail["standings"]}
            winner = (detail["standings"][0]["player"] if detail["standings"] and detail["stage"] == "finished"
                      and detail["teams"] is None else None)
            cache[pod["id"]] = {
                "slug": pod["slug"], "name": pod["name"], "fmt": pod["fmt"], "set": detail["set"] or set_code(pod["fmt"]),
                "start": pod["start_ts"], "stage": detail["stage"], "players": list(detail["players"]),
                "winner": winner, "results": results,
                "colours": {k: v.get("colours", "") for k, v in detail["players"].items()},
                "has_log": bool(store.log(pod["id"])), "team": detail["teams"] is not None}
        past.append(cache[pod["id"]])
    people = sorted({u for p in past for u in p["players"]} | {u for p in upcoming for u in p["players"]})
    index = {"updated": int(time.time()), "upcoming": upcoming, "past": past[::-1],
             "people": {u: person(profiles, int(u)) if u.isdigit() else u.removeprefix("dm:") for u in people}}
    files["data/index.json"] = json.dumps(index, ensure_ascii=False, separators=(",", ":"))
    return files


class GitHub:
    """Writes files to one branch of a repo in a single commit (Git data API). The token needs Contents:
    read and write on that repo only."""

    def __init__(self, token, repo, branch="gh-pages"):
        self.repo, self.branch = repo, branch
        self.headers = {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
                        "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "PodLauncherBot"}

    async def _call(self, session, method, path, body=None, ok=(200, 201)):
        async with session.request(method, f"{API}/repos/{self.repo}{path}", headers=self.headers, json=body) as r:
            data = await r.json(content_type=None)
            if r.status == 404 and method == "GET":
                return None
            if r.status not in ok:
                raise RuntimeError(f"GitHub {method} {path}: {r.status} {data}")
            return data

    async def commit(self, files, message):
        """files: {path: str | bytes}. Returns the new commit's sha, or None when nothing changed."""
        async with aiohttp.ClientSession() as s:
            ref = await self._call(s, "GET", f"/git/ref/heads/{self.branch}")
            parent = ref["object"]["sha"] if ref else None
            base_tree = (await self._call(s, "GET", f"/git/commits/{parent}"))["tree"]["sha"] if parent else None
            tree = []
            for path, content in sorted(files.items()):
                if isinstance(content, bytes):
                    blob = await self._call(s, "POST", "/git/blobs",
                                            {"content": base64.b64encode(content).decode(), "encoding": "base64"})
                    tree.append({"path": path, "mode": "100644", "type": "blob", "sha": blob["sha"]})
                else:
                    tree.append({"path": path, "mode": "100644", "type": "blob", "content": content})
            body = {"tree": tree} | ({"base_tree": base_tree} if base_tree else {})
            new_tree = await self._call(s, "POST", "/git/trees", body)
            if new_tree["sha"] == base_tree:
                return None
            c = await self._call(s, "POST", "/git/commits",
                                 {"message": message, "tree": new_tree["sha"], "parents": [parent] if parent else []})
            if parent:
                await self._call(s, "PATCH", f"/git/refs/heads/{self.branch}", {"sha": c["sha"]})
            else:
                await self._call(s, "POST", "/git/refs", {"ref": f"refs/heads/{self.branch}", "sha": c["sha"]})
            try:                    # pushes usually rebuild Pages anyway; this makes sure (needs Pages: write)
                await self._call(s, "POST", "/pages/builds", ok=(200, 201))
            except RuntimeError:
                pass
            return c["sha"]


def site_files(folder):
    """The site's own files (docs/), as {path: bytes}, plus .nojekyll so Pages serves them as they are."""
    out = {".nojekyll": b""}
    for f in folder.rglob("*"):
        if f.is_file() and "data" not in f.relative_to(folder).parts[:1]:
            out[f.relative_to(folder).as_posix()] = f.read_bytes()
    return out
