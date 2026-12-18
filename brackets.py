"""Single-elimination brackets (March Madness style), the pure logic: no database or Flask here.

Teams are listed best seed first. The bracket is the next power of two up, with the missing seeds as byes, so the top
seeds skip the first round (a 6-team fantasy playoff gives seeds 1 and 2 a bye). Games are numbered round by round:
first-round games come first and the final is last, so a game's two feeder games always have smaller numbers.

`winners` maps game number -> team index (0 = top seed). Used both for a player's picks and for real results.
"""

MIN_TEAMS = 2
MAX_TEAMS = 64


def bracket_size(n_teams):
    size = 2
    while size < n_teams:
        size *= 2
    return size


def seed_order(size):
    """Seeds in bracket order, so pairs meet in round 1 and the top seeds only meet late: 8 -> 1 8 4 5 2 7 3 6."""
    order = [1]
    while len(order) < size:
        total = 2 * len(order) + 1
        order = [x for s in order for x in (s, total - s)]
    return order


def build_games(n_teams):
    """Every game: {"id", "round", "feed": (game, game) or None, "teams": (team or None, team or None) for round 1,
    "bye": the team that advances without playing, or None}. A team of None in round 1 is a bye."""
    size = bracket_size(n_teams)
    order = seed_order(size)
    games, prev = [], []
    for i in range(size // 2):
        a, b = (order[2 * i] - 1, order[2 * i + 1] - 1)
        a, b = (a if a < n_teams else None), (b if b < n_teams else None)
        bye = a if b is None else (b if a is None else None)
        games.append({"id": len(games), "round": 0, "feed": None, "teams": (a, b), "bye": bye})
        prev.append(len(games) - 1)
    rnd = 1
    while len(prev) > 1:
        cur = []
        for i in range(0, len(prev), 2):
            games.append({"id": len(games), "round": rnd, "feed": (prev[i], prev[i + 1]), "teams": None, "bye": None})
            cur.append(len(games) - 1)
        prev, rnd = cur, rnd + 1
    return games


def round_count(n_teams):
    return bracket_size(n_teams).bit_length() - 1


def round_name(rnd, n_rounds):
    left = n_rounds - rnd  # 1 = final
    return {1: "Final", 2: "Semifinals", 3: "Quarterfinals"}.get(left, f"Round of {2 ** left}")


def winner_of(game, winners):
    """Who comes out of `game` given `winners` (byes advance on their own); None while unknown."""
    if game["bye"] is not None:
        return game["bye"]
    return winners.get(game["id"])


def participants(games, gid, winners):
    """The two teams in game gid as far as `winners` says, (None for a slot not yet decided)."""
    g = games[gid]
    if g["feed"] is None:
        return g["teams"]
    return tuple(winner_of(games[f], winners) for f in g["feed"])


def playable(games):
    """Games that are actually played (pickable and scored): everything but first-round byes."""
    return [g for g in games if g["bye"] is None]


def clean_picks(games, picks):
    """Keep only picks that are possible: each pick must be one of the two teams the player's own earlier picks
    send into that game. Games are checked in order, so a dropped pick also drops later picks that relied on it."""
    out = {}
    for g in games:
        if g["bye"] is not None:
            continue
        t = picks.get(g["id"])
        if t is not None and t in participants(games, g["id"], out):
            out[g["id"]] = t
    return out


def score(games, picks, results):
    """(correct picks, points): one correct pick is 1; points weight later rounds more (1, 2, 4, ...) and break
    ties between brackets with the same number right."""
    correct = points = 0
    for g in games:
        gid = g["id"]
        if g["bye"] is None and gid in results and picks.get(gid) == results[gid]:
            correct += 1
            points += 2 ** g["round"]
    return correct, points


def ready_games(games, results):
    """Games whose two teams are known but that have no result yet: the ones an admin can settle next."""
    out = []
    for g in games:
        if g["bye"] is not None or g["id"] in results:
            continue
        a, b = participants(games, g["id"], results)
        if a is not None and b is not None:
            out.append(g["id"])
    return out


def next_game(games, gid):
    """The game the winner of gid plays in next, or None for the final."""
    for g in games:
        if g["feed"] and gid in g["feed"]:
            return g["id"]
    return None


def undoable(games, results, gid):
    """A result can be taken back while the game it feeds has no result yet."""
    nxt = next_game(games, gid)
    return gid in results and (nxt is None or nxt not in results)


def final_id(games):
    return games[-1]["id"]


def parse_winners(raw):
    """JSON-decoded {"3": 1} -> {3: 1}, dropping anything malformed."""
    out = {}
    for k, v in (raw or {}).items():
        try:
            out[int(k)] = int(v)
        except (TypeError, ValueError):
            continue
    return out


# ---------------------------------------------------------------- odds
# prob(gid, a, b) is the chance team a beats team b if they meet in game gid. The site passes one that uses the
# game's "who wins" market price when that market is open, and seed_prob otherwise.

def seed_prob(a, b):
    """Chance team a beats team b from seeds alone (0 = top seed), from the square roots of the seeds:
    1 vs 2 is 59%, 1 vs 4 is 67%, 1 vs 8 is 74%, 1 vs 16 is 80%, 8 vs 9 is 51%."""
    ra, rb = (a + 1) ** 0.5, (b + 1) ** 0.5
    return rb / (ra + rb)


def _seed_only(gid, a, b):
    return seed_prob(a, b)


def advance_odds(games, results, prob=_seed_only):
    """{game id: {team: chance that team wins the game}}, with real results counting as certain. The final's
    entry is each team's chance of winning the whole bracket."""
    out = {}
    for g in games:
        gid = g["id"]
        if g["bye"] is not None:
            out[gid] = {g["bye"]: 1.0}
            continue
        if gid in results:
            out[gid] = {results[gid]: 1.0}
            continue
        sides = ([{g["teams"][0]: 1.0}, {g["teams"][1]: 1.0}] if g["feed"] is None
                 else [out[f] for f in g["feed"]])
        d = {}
        for a, pa in sides[0].items():
            for b, pb in sides[1].items():
                p = prob(gid, a, b)
                d[a] = d.get(a, 0.0) + pa * pb * p
                d[b] = d.get(b, 0.0) + pa * pb * (1.0 - p)
        out[gid] = d
    return out


def simulate(games, results, rng, prob=_seed_only):
    """One random way the rest of the bracket could go: results plus a winner for every undecided game."""
    w = dict(results)
    for g in games:
        if g["bye"] is not None or g["id"] in w:
            continue
        a, b = participants(games, g["id"], w)
        w[g["id"]] = a if rng.random() < prob(g["id"], a, b) else b
    return w


def eliminated(games, results):
    """Teams that have lost a game."""
    out = set()
    for gid, team in results.items():
        for t in participants(games, gid, results):
            if t is not None and t != team:
                out.add(t)
    return out


def max_correct(games, picks, results):
    """The most correct picks a bracket can still end with: what it has right, plus every undecided game it picked
    a team that's still alive for."""
    out = eliminated(games, results)
    correct, _ = score(games, picks, results)
    return correct + sum(1 for g in playable(games)
                         if g["id"] not in results and picks.get(g["id"]) is not None and picks[g["id"]] not in out)


def entry_odds(games, results, entries, rng, sims, prob=_seed_only):
    """For each bracket in `entries` (each {"picks": winners}, listed in tie-break order: whoever entered first
    first), its chance of finishing 1st and of finishing top 3, by playing out the rest `sims` times."""
    undecided = [g for g in playable(games) if g["id"] not in results]
    base, todo = [], []
    for e in entries:
        c, p = score(games, e["picks"], results)
        base.append((c, p))
        todo.append([(g["id"], e["picks"][g["id"]], 2 ** g["round"]) for g in undecided if g["id"] in e["picks"]])
    n = len(entries)
    first, top3 = [0] * n, [0] * n
    if n == 0:
        return []
    for _ in range(sims if undecided else 1):
        w = simulate(games, results, rng, prob)
        ranked = []
        for i in range(n):
            c, p = base[i]
            for gid, t, wt in todo[i]:
                if w[gid] == t:
                    c += 1
                    p += wt
            ranked.append((-c, -p, i))
        ranked.sort()
        first[ranked[0][2]] += 1
        for r in ranked[:3]:
            top3[r[2]] += 1
    total = sims if undecided else 1
    return [{"first": first[i] / total, "top3": top3[i] / total} for i in range(n)]


SEED_WEIGHT = 10  # the seed odds count as this many brackets' worth of picks in pick_prob


def pick_counts(entries_picks):
    """{game: {team: how many brackets picked that team to win that game}} from a list of picks dicts."""
    out = {}
    for picks in entries_picks:
        for gid, t in picks.items():
            out.setdefault(gid, {})
            out[gid][t] = out[gid].get(t, 0) + 1
    return out


def pick_prob(counts, gid, a, b, weight=SEED_WEIGHT):
    """Chance team a beats team b in game gid, from the seeds and the brackets that picked either to win it. The
    seed odds act as `weight` brackets' worth of picks: with no picks it's the seed odds, and the more brackets pick
    one side, the more the crowd decides it."""
    g = counts.get(gid, {})
    na, nb = g.get(a, 0), g.get(b, 0)
    return (weight * seed_prob(a, b) + na) / (weight + na + nb)
