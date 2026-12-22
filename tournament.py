"""Pairings and standings, with no Discord in them.

Matches are dicts {a, b, a_wins, b_wins} (b None = a bye; wins None = not reported). Swiss: 3 points a match win,
1 a draw; ties broken by opponents' match-win %, game-win %, opponents' game-win % (each floored at 33%, byes left
out of opponents' numbers), as in Magic tournaments. Team draft: two teams, everyone plays the other team once.
"""
import random


def records(players, matches):
    rec = {p: {"mw": 0, "ml": 0, "md": 0, "gw": 0, "gl": 0, "opps": [], "byes": 0} for p in players}
    for m in matches:
        a, b, aw, bw = m["a"], m["b"], m["a_wins"], m["b_wins"]
        if aw is None or a not in rec:
            continue
        if b is None:
            rec[a]["mw"] += 1
            rec[a]["byes"] += 1
            continue
        if b not in rec:
            continue
        for p, q, w, l in ((a, b, aw, bw), (b, a, bw, aw)):
            r = rec[p]
            r["gw"] += w
            r["gl"] += l
            r["opps"].append(q)
            r["mw" if w > l else "ml" if w < l else "md"] += 1
    return rec


def standings(players, matches):
    """[{player, place, points, mw, ml, md, gw, gl, omw, gwp, ogw}] best first."""
    rec = records(players, matches)

    def mwp(p):
        r = rec[p]
        played = r["mw"] + r["ml"] + r["md"] - r["byes"]
        return max(1 / 3, (3 * (r["mw"] - r["byes"]) + r["md"]) / (3 * played)) if played else 1 / 3

    def gwp(p):
        r = rec[p]
        return max(1 / 3, r["gw"] / (r["gw"] + r["gl"])) if r["gw"] + r["gl"] else 1 / 3

    rows = []
    for p in players:
        r = rec[p]
        opps = r["opps"]
        rows.append({"player": p, "points": 3 * r["mw"] + r["md"], "mw": r["mw"], "ml": r["ml"], "md": r["md"],
                     "gw": r["gw"], "gl": r["gl"],
                     "omw": sum(mwp(o) for o in opps) / len(opps) if opps else 0.0,
                     "gwp": gwp(p), "ogw": sum(gwp(o) for o in opps) / len(opps) if opps else 0.0})
    rows.sort(key=lambda x: (-x["points"], -x["omw"], -x["gwp"], -x["ogw"]))
    for i, x in enumerate(rows):
        same = i and all(abs(x[k] - rows[i - 1][k]) < 1e-9 for k in ("points", "omw", "gwp", "ogw"))
        x["place"] = rows[i - 1]["place"] if same else i + 1
    return rows


def swiss(players, matches, round_, seats=None, rng=None):
    """Pairings [(a, b)] for the next Swiss round (b None = bye). Round 1 pairs across the table when seats are known
    (seat i against seat i + n/2, so you don't face the players next to you), else at random. Later rounds pair players
    on the same points, avoiding rematches where possible. The bye goes to the lowest player who hasn't had one."""
    rng = rng or random.Random()
    players = list(players)
    rec = records(players, matches)
    if round_ == 1:
        order = sorted(players, key=lambda p: seats.get(p, 99)) if seats else rng.sample(players, len(players))
        bye = None
        if len(order) % 2:
            bye = order.pop(rng.randrange(len(order)) if not seats else len(order) - 1)
        half = len(order) // 2
        pairs = [(order[i], order[i + half]) for i in range(half)]
        return pairs + ([(bye, None)] if bye is not None else [])
    points = {p: 3 * rec[p]["mw"] + rec[p]["md"] for p in players}
    order = sorted(players, key=lambda p: (-points[p], rng.random()))
    bye = None
    if len(order) % 2:
        for p in reversed(order):
            if rec[p]["byes"] == 0:
                bye = p
                break
        bye = order[-1] if bye is None else bye
        order.remove(bye)
    played = {frozenset((m["a"], m["b"])) for m in matches if m["b"] is not None}

    def solve(rest):
        if not rest:
            return []
        p = rest[0]
        for q in rest[1:]:
            if frozenset((p, q)) not in played:
                tail = solve([x for x in rest[1:] if x != q])
                if tail is not None:
                    return [(p, q)] + tail
        return None

    pairs = solve(order) or [(order[i], order[i + 1]) for i in range(0, len(order), 2)]   # rematches if unavoidable
    return pairs + ([(bye, None)] if bye is not None else [])


def teams_from_seats(players, seats=None):
    """Two teams, alternating round the table (Draftmancer's team draft seats teammates every other seat)."""
    order = sorted(players, key=lambda p: seats.get(p, 99)) if seats else list(players)
    return order[0::2], order[1::2]


def team_round(team_a, team_b, round_):
    """Round r of a team draft: A[i] plays B[(i + r - 1) % n], so each player meets a different opponent."""
    n = min(len(team_a), len(team_b))
    return [(team_a[i], team_b[(i + round_ - 1) % n]) for i in range(n)]


def team_score(team_a, team_b, matches):
    a, b = set(team_a), set(team_b)
    sa = sum(1 for m in matches if m["a_wins"] is not None and m["b"] is not None and (
        (m["a"] in a and m["a_wins"] > m["b_wins"]) or (m["b"] in a and m["b_wins"] > m["a_wins"])))
    sb = sum(1 for m in matches if m["a_wins"] is not None and m["b"] is not None and (
        (m["a"] in b and m["a_wins"] > m["b_wins"]) or (m["b"] in b and m["b_wins"] > m["a_wins"])))
    return sa, sb
