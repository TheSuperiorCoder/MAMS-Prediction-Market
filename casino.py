"""Casino games: slots and blackjack. Pure game logic only; balances and the database live in app.py.

All randomness comes from the operating system (secrets.SystemRandom), so results can't be predicted, and all game
state stays on the server: the player never sees the deck or the dealer's hidden card until the hand is over.
"""

import secrets

_rng = secrets.SystemRandom()

# ---------------------------------------------------------------- slots
# Three independent reels. Each symbol's weight is how many of the reel's 21 stops show it.
SLOT_SYMBOLS = {  # key: (emoji, weight, pays for three in a row, as a multiple of the bet)
    "cherry": ("🍒", 6, 3),
    "lemon": ("🍋", 5, 5),
    "bell": ("🔔", 4, 10),
    "star": ("⭐", 3, 25),
    "diamond": ("💎", 2, 100),
    "seven": ("7️⃣", 1, 250),
}
SLOT_TWO_CHERRIES = 2   # any two cherries (not three)
SLOT_FIRST_CHERRY = 1   # a single cherry on the first reel gives the bet back
# With these numbers the machine pays back about 88.9% of what's bet over time and something wins on about 37% of
# spins (tests/test_casino.py works it out exactly).
_SLOT_KEYS = list(SLOT_SYMBOLS)
_SLOT_WEIGHTS = [SLOT_SYMBOLS[k][1] for k in _SLOT_KEYS]


def slot_multiplier(reels):
    """What a spin pays, as a multiple of the bet (0 for nothing)."""
    a, b, c = reels
    if a == b == c:
        return SLOT_SYMBOLS[a][2]
    cherries = list(reels).count("cherry")
    if cherries == 2:
        return SLOT_TWO_CHERRIES
    if a == "cherry":
        return SLOT_FIRST_CHERRY
    return 0


def spin_reels():
    return [_rng.choices(_SLOT_KEYS, weights=_SLOT_WEIGHTS)[0] for _ in range(3)]


def slot_emoji(key):
    return SLOT_SYMBOLS[key][0]


def reel_strip(final, length):
    """Symbols for a reel to scroll past before stopping on `final`, plus one after it that peeks in as the reel
    bounces to a stop (just for the animation; the result is already decided)."""
    filler = [slot_emoji(k) for k in _rng.choices(_SLOT_KEYS, weights=_SLOT_WEIGHTS, k=length)]
    return filler[:-1] + [slot_emoji(final)] + filler[-1:]


# ---------------------------------------------------------------- blackjack
# Six decks, reshuffled for every hand (so counting cards does nothing). Blackjack pays 3 to 2, the dealer stands on
# every 17 and checks for blackjack before you act, you can double on your first two cards, and there's no splitting
# or insurance.
BJ_DECKS = 6
RANKS = ["A", "2", "3", "4", "5", "6", "7", "8", "9", "10", "J", "Q", "K"]
SUITS = ["♠", "♥", "♦", "♣"]


def new_shoe():
    shoe = [r + s for _ in range(BJ_DECKS) for s in SUITS for r in RANKS]
    _rng.shuffle(shoe)
    return shoe


def card_rank(card):
    return card[:-1]


def hand_value(cards):
    """(best total, soft): soft means an ace is still being counted as 11."""
    total, aces = 0, 0
    for c in cards:
        r = card_rank(c)
        if r == "A":
            total, aces = total + 11, aces + 1
        elif r in ("J", "Q", "K"):
            total += 10
        else:
            total += int(r)
    while total > 21 and aces:
        total, aces = total - 10, aces - 1
    return total, aces > 0


def is_blackjack(cards):
    return len(cards) == 2 and hand_value(cards)[0] == 21


def deal(shoe):
    """Start a hand: player gets cards 1 and 3, dealer 2 and 4 (the dealer's second card is face down)."""
    player = [shoe.pop()]
    dealer = [shoe.pop()]
    player.append(shoe.pop())
    dealer.append(shoe.pop())
    return {"shoe": shoe, "player": player, "dealer": dealer, "doubled": False}


def dealer_play(state):
    """Dealer draws to 17 or more (standing on soft 17 too)."""
    while hand_value(state["dealer"])[0] < 17:
        state["dealer"].append(state["shoe"].pop())


def settle(state):
    """Outcome of a finished hand and what it pays back, as a multiple of the total amount bet (bet, or 2x if doubled):
    ('blackjack', 2.2), ('win', 1.8), ('push', 1) or ('lose', 0) — ~90% overall payback with standard 6-deck odds."""
    p, d = state["player"], state["dealer"]
    pv, dv = hand_value(p)[0], hand_value(d)[0]
    if is_blackjack(p) and not is_blackjack(d):
        return "blackjack", 2.2
    if is_blackjack(d) and not is_blackjack(p):
        return "lose", 0
    if is_blackjack(p) and is_blackjack(d):
        return "push", 1
    if pv > 21:
        return "lose", 0
    if dv > 21 or pv > dv:
        return "win", 1.8
    if pv == dv:
        return "push", 1
    return "lose", 0


# ---------------------------------------------------------------- plinko
# 8 rows of pegs -> 9 buckets (binomial(8, k) / 256). Each bounce is an independent 50/50 L/R coin flip.
# All three risk modes pay back ~89.5%–91.3% over time.
PLINKO_ROWS = 8
PLINKO_TABLES = {
    "low":    [5, 2, 1.2, 0.8, 0.5, 0.8, 1.2, 2, 5],
    "medium": [10, 3, 1.5, 0.5, 0.3, 0.5, 1.5, 3, 10],
    "high":   [30, 5, 1.2, 0.2, 0, 0.2, 1.2, 5, 30],
}


def drop_plinko(risk="medium"):
    """Drop one Plinko ball down PLINKO_ROWS pegs. Returns (path, bucket_index, multiplier)."""
    risk = risk if risk in PLINKO_TABLES else "medium"
    path = [_rng.randint(0, 1) for _ in range(PLINKO_ROWS)]
    bucket = sum(path)
    mult = PLINKO_TABLES[risk][bucket]
    return path, bucket, mult


# ---------------------------------------------------------------- mines
# 5x5 grid (25 tiles). Each safe reveal multiplies your bet by 0.90 * fair odds (~90% RTP at every step).
MINES_TILES = 25
MINES_PRESETS = (3, 5, 10, 15)
MINES_RTP = 0.90


def new_mines_board(mine_count):
    """Create a new 5x5 Mines state with `mine_count` hidden mines."""
    mines = sorted(_rng.sample(range(MINES_TILES), mine_count))
    return {"mines": mines, "revealed": [], "mine_count": mine_count}


def mines_multiplier(mine_count, revealed_count):
    """Payout multiplier after revealing `revealed_count` safe tiles with `mine_count` mines (~90% RTP)."""
    if revealed_count <= 0:
        return 1.0
    fair = 1.0
    for i in range(revealed_count):
        fair *= (MINES_TILES - i) / (MINES_TILES - mine_count - i)
    return int(fair * MINES_RTP * 100.0 + 1e-9) / 100.0


# ---------------------------------------------------------------- hi-lo
# Draw from a full 52-card deck each turn (independent draws, exact rank probabilities, ~90% RTP per guess).
HILO_RTP = 0.90
HILO_MAX_MULT = 1000.0
HILO_RANK_VAL = {"A": 1, "2": 2, "3": 3, "4": 4, "5": 5, "6": 6, "7": 7,
                 "8": 8, "9": 9, "10": 10, "J": 11, "Q": 12, "K": 13}
_FULL_DECK = [r + s for s in SUITS for r in RANKS]


def draw_hilo_card():
    return _rng.choice(_FULL_DECK)


def hilo_options(card):
    """Valid guesses for `card` as {choice: (label, step_multiplier, prob)}."""
    v = HILO_RANK_VAL[card_rank(card)]
    out = {}
    if v == 1:  # Ace (lowest): Higher or Same
        p_hi, p_same = 12 / 13, 1 / 13
        out["high"] = ("Higher", int(HILO_RTP / p_hi * 100 + 1e-9) / 100.0, p_hi)
        out["same"] = ("Same", int(HILO_RTP / p_same * 100 + 1e-9) / 100.0, p_same)
    elif v == 13:  # King (highest): Lower or Same
        p_lo, p_same = 12 / 13, 1 / 13
        out["low"] = ("Lower", int(HILO_RTP / p_lo * 100 + 1e-9) / 100.0, p_lo)
        out["same"] = ("Same", int(HILO_RTP / p_same * 100 + 1e-9) / 100.0, p_same)
    else:
        p_hi = (14 - v) / 13
        p_lo = v / 13
        out["high"] = ("Higher or same", int(HILO_RTP / p_hi * 100 + 1e-9) / 100.0, p_hi)
        out["low"] = ("Lower or same", int(HILO_RTP / p_lo * 100 + 1e-9) / 100.0, p_lo)
    return out


def hilo_wins(current_card, next_card, choice):
    v1 = HILO_RANK_VAL[card_rank(current_card)]
    v2 = HILO_RANK_VAL[card_rank(next_card)]
    if choice == "same":
        return v2 == v1
    if choice == "high":
        return (v2 > v1) if v1 == 1 else (v2 >= v1)
    if choice == "low":
        return (v2 < v1) if v1 == 13 else (v2 <= v1)
    return False


# ---------------------------------------------------------------- tower (doors)
# 8 rows, 3 doors per row. Easy: 2 safe doors + 1 bomb (1.35x/row). Hard: 1 safe door + 2 bombs (2.70x/row).
TOWER_ROWS = 8
TOWER_DOORS = 3
TOWER_MODES = {
    "easy": {"bombs": 1, "step_mult": 1.35, "label": "Easy (2 safe, 1.35×/row)"},
    "hard": {"bombs": 2, "step_mult": 2.70, "label": "Hard (1 safe, 2.70×/row)"},
}
TOWER_MAX_MULT = 1000.0


def new_tower_board(mode="easy"):
    """Generate 8 rows of 3 doors each with hidden bomb indices."""
    mode = mode if mode in TOWER_MODES else "easy"
    bombs = TOWER_MODES[mode]["bombs"]
    rows = [sorted(_rng.sample(range(TOWER_DOORS), bombs)) for _ in range(TOWER_ROWS)]
    return {"mode": mode, "rows": rows, "picks": [], "row": 0}


def tower_multiplier(mode, cleared_rows):
    if cleared_rows <= 0:
        return 1.0
    step = TOWER_MODES.get(mode, TOWER_MODES["easy"])["step_mult"]
    return min(TOWER_MAX_MULT, int((step ** cleared_rows) * 100.0 + 1e-9) / 100.0)
