"""MAMS Jobs & Careers — pure game logic (no Flask or SQLite imports).

Three distinct STEM career paths replacing the effortless daily bonus (1 shift OR Collect Welfare per day):
  1. quant  — 2-minute hard math / EV / odds sprint (accuracy-weighted pay, ~Ⓜ300 strong avg, Ⓜ500 max, 40 XP ladder)
  2. doctor — 1-minute live ER Triage monitor (unpaid residency -> Ⓜ400 guaranteed flat salary, 50 XP ladder)
  3. swe    — 1-hour remote workday with 5 typing pings at 10, 22, 34, 46, 58 min (2-min windows, Ⓜ300 flat max, 20 XP)

Failing a shift costs -3 XP (floored at 0, recalculating rank from XP rather than always dropping a full rank).
"""

import math
import secrets

_rng = secrets.SystemRandom()

WELFARE_AMOUNT = 50.0
DEMOTION_XP_PENALTY = 3

QUANT_SECONDS = 120
DOCTOR_SECONDS = 60
SWE_SECONDS = 3600
SWE_PING_MINUTES = (10, 22, 34, 46, 58)  # 5 pings, 2-min windows -> ends cleanly on the hour (60:00)
SWE_PING_WINDOW_SECONDS = 120

CAREERS = {
    "quant": {
        "key": "quant",
        "name": "Wall Street Quant",
        "emoji": "📊",
        "tagline": "2-minute brutal math, odds & EV sprint. High ceiling, zero mercy for guessing.",
        "duration_label": "2 min sprint",
        "duration_sec": QUANT_SECONDS,
        "pay_label": "Up to Ⓜ700 (Ⓜ1,000 flawless)",
        "ranks": [
            {"rank": 1, "title": "Summer Intern",      "min_xp": 0,  "pay": 350.0,  "normal_pay": 245.0, "pass_quota": 6,  "quota": 9,  "max_q": 15, "bonus": 0.0, "note": "Gets the MD's iced coffee & computes spreads"},
            {"rank": 2, "title": "Junior Quant",       "min_xp": 6,  "pay": 475.0,  "normal_pay": 335.0, "pass_quota": 7,  "quota": 10, "max_q": 16, "bonus": 0.0, "note": "Finally trusted with a dual-monitor setup"},
            {"rank": 3, "title": "Quant Strat",        "min_xp": 14, "pay": 625.0,  "normal_pay": 440.0, "pass_quota": 8,  "quota": 11, "max_q": 17, "bonus": 0.0, "note": "Calls every lucky guess 'statistically significant alpha'"},
            {"rank": 4, "title": "Portfolio Manager",  "min_xp": 25, "pay": 800.0,  "normal_pay": 560.0, "pass_quota": 9,  "quota": 12, "max_q": 19, "bonus": 0.0, "note": "Wears a Patagonia vest in July"},
            {"rank": 5, "title": "Managing Director",  "min_xp": 40, "pay": 1000.0, "normal_pay": 700.0, "pass_quota": 10, "quota": 13, "max_q": 20, "bonus": 0.0, "note": "Still uses Excel without touching the mouse"},
        ],
    },
    "doctor": {
        "key": "doctor",
        "name": "Doctor / Surgeon",
        "emoji": "🩺",
        "tagline": "1-minute live ER Triage monitor. Brutal unpaid residency → Ⓜ400 guaranteed flat pay.",
        "duration_label": "1 min ER shift",
        "duration_sec": DOCTOR_SECONDS,
        "pay_label": "Ⓜ0 → Ⓜ400 flat salary",
        "ranks": [
            {"rank": 1, "title": "Med Student",         "min_xp": 0,  "pay": 0.0,   "bonus": 0.0,   "note": "Working purely for 'clinical exposure' & Anki flashcards"},
            {"rank": 2, "title": "Intern",              "min_xp": 6,  "pay": 35.0,  "bonus": 0.0,   "note": "Barely covers cafeteria coffee"},
            {"rank": 3, "title": "Resident",            "min_xp": 15, "pay": 115.0, "bonus": 0.0,   "note": "80-hour weeks, pager never stops buzzing"},
            {"rank": 4, "title": "Attending Physician", "min_xp": 30, "pay": 275.0, "bonus": 250.0, "note": "Board certified! +Ⓜ250 graduation bonus"},
            {"rank": 5, "title": "Chief of Surgery",    "min_xp": 50, "pay": 400.0, "bonus": 500.0, "note": "Guaranteed Ⓜ400/shift + Ⓜ500 signing bonus"},
        ],
    },
    "swe": {
        "key": "swe",
        "name": "Corporate SWE",
        "emoji": "💻",
        "tagline": "1-hour remote workday. Type 5 Slack pings (at 10, 22, 34, 46, 58m) to stay off a PIP.",
        "duration_label": "1 hr (5× 2m pings)",
        "duration_sec": SWE_SECONDS,
        "pay_label": "Ⓜ100 → Ⓜ300 flat salary",
        "ranks": [
            {"rank": 1, "title": "L3 Junior Dev",  "min_xp": 0,  "pay": 100.0, "bonus": 0.0, "note": "Broke staging on day two"},
            {"rank": 2, "title": "L4 SWE",         "min_xp": 3,  "pay": 150.0, "bonus": 0.0, "note": "Approves PRs with 'LGTM' after 4 seconds"},
            {"rank": 3, "title": "L5 Senior SWE",  "min_xp": 7,  "pay": 200.0, "bonus": 0.0, "note": "Suggests rewriting everything in Rust"},
            {"rank": 4, "title": "L6 Staff SWE",   "min_xp": 13, "pay": 250.0, "bonus": 0.0, "note": "Attends 6 hours of architecture syncs a day"},
            {"rank": 5, "title": "L7 Principal",   "min_xp": 20, "pay": 300.0, "bonus": 0.0, "note": "Writes 4 lines of code a quarter, still gets promoted"},
        ],
    },
}

CAREER_ORDER = ("quant", "doctor", "swe")


def rank_for_xp(career_key, xp):
    """Return (rank_dict, next_rank_dict_or_None) for a career and XP total."""
    ranks = CAREERS[career_key]["ranks"]
    cur = ranks[0]
    nxt = ranks[1] if len(ranks) > 1 else None
    for i, r in enumerate(ranks):
        if xp >= r["min_xp"]:
            cur = r
            nxt = ranks[i + 1] if i + 1 < len(ranks) else None
    return cur, nxt


def apply_xp_delta(career_key, old_xp, delta):
    """Apply `delta` (positive or -3 penalty) floored at 0. Returns (new_xp, old_rank, new_rank, grad_bonus)."""
    old_r, _ = rank_for_xp(career_key, old_xp)
    new_xp = max(0, int(old_xp) + int(delta))
    new_r, _ = rank_for_xp(career_key, new_xp)
    grad_bonus = 0.0
    if new_r["rank"] > old_r["rank"]:
        # One-time graduation bonus only triggers when crossing into a higher rank
        grad_bonus = float(new_r.get("bonus", 0.0))
    return new_xp, old_r, new_r, grad_bonus


# ---------------------------------------------------------------- Wall Street Quant

def _gen_quant_by_kind(kind):
    """Procedurally generate one INTEGER-ONLY Quant problem of the requested template kind.
    Uses dynamic number generation (thousands of unique problems) so questions don't repeat or get memorized."""
    if kind == "mul_easy":
        a = _rng.randint(12, 26)
        b = _rng.randint(6, 13)
        return {"prompt": f"{a} × {b}", "answer": a * b, "unit": "", "hint": "Exact whole number"}

    if kind == "mul":
        a = _rng.randint(15, 38)
        b = _rng.randint(8, 18)
        return {"prompt": f"{a} × {b}", "answer": a * b, "unit": "", "hint": "Exact whole number"}

    if kind == "mul_hard":
        a = _rng.randint(27, 79)
        b = _rng.randint(14, 34)
        return {"prompt": f"{a} × {b}", "answer": a * b, "unit": "", "hint": "Exact whole number"}

    if kind == "mul_boss":
        a = _rng.randint(46, 98)
        b = _rng.randint(26, 59)
        return {"prompt": f"{a} × {b}", "answer": a * b, "unit": "", "hint": "Exact whole number"}

    if kind == "div_exact":
        b = _rng.randint(7, 21)
        a = _rng.randint(12, 48)
        return {"prompt": f"{a * b} ÷ {b}", "answer": a, "unit": "", "hint": "Exact whole number"}

    if kind == "square_easy":
        n = _rng.randint(11, 21)
        return {"prompt": f"{n}²", "answer": n * n, "unit": "", "hint": "Exact whole number"}

    if kind == "square":
        n = _rng.randint(14, 32)
        return {"prompt": f"{n}²", "answer": n * n, "unit": "", "hint": "Exact whole number"}

    if kind == "est_sqrt":
        root = _rng.randint(11, 36)
        lo = int((root - 0.35) ** 2)
        hi = int((root + 0.35) ** 2)
        n = _rng.randint(lo, hi)
        return {"prompt": f"Closest whole number to √{n}?", "answer": round(math.sqrt(n)), "unit": "", "hint": "Mental estimate (whole number)"}

    if kind == "est_cbrt":
        root = _rng.randint(4, 11)
        lo = int((root - 0.32) ** 3)
        hi = int((root + 0.32) ** 3)
        n = _rng.randint(lo, hi)
        return {"prompt": f"Closest whole number to ∛{n}?", "answer": round(n ** (1.0 / 3.0)), "unit": "", "hint": "Mental estimate (whole number)"}

    if kind == "power":
        b, e = _rng.choice([
            (2, 6), (2, 7), (2, 8), (2, 9), (2, 10), (2, 11),
            (3, 4), (3, 5), (3, 6), (4, 3), (4, 4), (4, 5),
            (5, 3), (5, 4), (6, 3), (7, 3), (8, 3), (9, 3), (11, 3),
        ])
        return {"prompt": f"{b}^{e}", "answer": b ** e, "unit": "", "hint": "Exact whole number"}

    if kind == "power_hard":
        pool = [
            (2, 7), (2, 8), (2, 9), (2, 10), (3, 4), (3, 5),
            (4, 3), (4, 4), (5, 3), (5, 4), (6, 3), (7, 3), (8, 3), (9, 2), (12, 2), (15, 2),
        ]
        (b1, e1), (b2, e2) = _rng.sample(pool, 2)
        if b1 ** e1 < b2 ** e2:
            (b1, e1), (b2, e2) = (b2, e2), (b1, e1)
        op = _rng.choice(["+", "-"])
        ans = (b1 ** e1) + (b2 ** e2) if op == "+" else (b1 ** e1) - (b2 ** e2)
        return {"prompt": f"{b1}^{e1} {op} {b2}^{e2}", "answer": ans, "unit": "", "hint": "Exact whole number"}

    if kind == "factorial":
        n = _rng.randint(6, 12)
        diff = _rng.choice([2, 2, 3]) if n <= 10 else 2
        k = n - diff
        ans = math.factorial(n) // math.factorial(k)
        return {"prompt": f"{n}! / {k}!", "answer": ans, "unit": "", "hint": "Exact whole number"}

    if kind == "comb":
        n = _rng.randint(6, 12)
        k = _rng.choice([2, 2, 3]) if n <= 10 else 2
        return {"prompt": f"C({n}, {k})  [“{n} choose {k}”]", "answer": math.comb(n, k), "unit": "", "hint": "Exact whole number"}

    if kind == "comb_hard":
        n = _rng.randint(8, 15)
        k = _rng.choice([3, 4]) if n <= 11 else _rng.choice([2, 3])
        return {"prompt": f"C({n}, {k})  [“{n} choose {k}”]", "answer": math.comb(n, k), "unit": "", "hint": "Exact whole number"}

    if kind == "diff_sq":
        a = _rng.randint(18, 48)
        b = _rng.randint(7, a - 4)
        return {"prompt": f"{a}² − {b}²", "answer": a * a - b * b, "unit": "", "hint": "Hint: (a−b)(a+b)"}

    if kind == "mod":
        m = _rng.choice([6, 7, 8, 9, 11, 12])
        n = _rng.randint(45, 220)
        return {"prompt": f"{n} mod {m}  (remainder)", "answer": n % m, "unit": "", "hint": "Whole number remainder"}

    if kind == "mod_hard":
        m = _rng.choice([7, 9, 11, 13])
        a = _rng.randint(15, 55)
        b = _rng.randint(12, 42)
        return {"prompt": f"({a} × {b}) mod {m}", "answer": (a * b) % m, "unit": "", "hint": "Whole number remainder"}

    if kind == "linear_eq_easy":
        a = _rng.randint(3, 9)
        x = _rng.randint(2, 18)
        b = _rng.randint(-25, 25)
        while b == 0:
            b = _rng.randint(-25, 25)
        c = a * x + b
        sign = f"+ {b}" if b > 0 else f"− {-b}"
        return {"prompt": f"Solve for x: {a}x {sign} = {c}", "answer": x, "unit": "", "hint": "Exact whole number"}

    if kind == "linear_eq":
        a = _rng.randint(4, 15)
        x = _rng.randint(-12, 24)
        while x == 0:
            x = _rng.randint(-12, 24)
        b = _rng.randint(-45, 45)
        while b == 0:
            b = _rng.randint(-45, 45)
        c = a * x + b
        sign = f"+ {b}" if b > 0 else f"− {-b}"
        return {"prompt": f"Solve for x: {a}x {sign} = {c}", "answer": x, "unit": "", "hint": "Signed whole number"}

    if kind == "weighted_avg":
        n = _rng.randint(3, 8)
        avg = _rng.randint(12, 65)
        delta = _rng.choice([-6, -5, -4, -3, -2, 2, 3, 4, 5, 6, 7])
        new_avg = avg + delta
        added = new_avg * (n + 1) - avg * n
        return {
            "prompt": f"Avg of {n} numbers is {avg}; add {added} → new avg?",
            "answer": new_avg, "unit": "", "hint": "Exact whole number",
        }

    if kind == "seq_sum":
        start = _rng.randint(1, 25)
        length = _rng.randint(6, 18)
        end = start + length - 1
        ans = (start + end) * length // 2
        return {"prompt": f"Sum of integers from {start} to {end}?", "answer": ans, "unit": "", "hint": "Exact whole number"}

    if kind == "pct":
        p = _rng.choice([12, 15, 16, 18, 20, 22, 24, 25, 28, 30, 32, 35, 36, 40, 45, 55, 60, 65, 72, 75, 85])
        step = 100 // math.gcd(p, 100)
        lo_k = max(2, (100 + step - 1) // step)
        hi_k = max(lo_k, 800 // step)
        base = _rng.randint(lo_k, hi_k) * step
        return {"prompt": f"{p}% of {base}", "answer": (p * base) // 100, "unit": "", "hint": "Exact whole number"}

    if kind == "pct_hard":
        p = _rng.choice([13, 14, 17, 19, 23, 26, 27, 29, 34, 37, 38, 42, 43, 47, 54, 58, 62, 63, 67, 74, 78, 83])
        step = 100 // math.gcd(p, 100)
        lo_k = max(2, (200 + step - 1) // step)
        hi_k = max(lo_k, 1100 // step)
        base = _rng.randint(lo_k, hi_k) * step
        return {"prompt": f"{p}% of {base}", "answer": (p * base) // 100, "unit": "", "hint": "Exact whole number"}

    if kind == "ev_simple":
        p = _rng.randrange(15, 90, 5)
        step = 100 // math.gcd(p, 100)
        lo_k = max(3, (120 + step - 1) // step)
        hi_k = max(lo_k, 1000 // step)
        win = _rng.randint(lo_k, hi_k) * step
        return {
            "prompt": f"EV: {p}% chance to win Ⓜ{win}, else Ⓜ0",
            "answer": (p * win) // 100, "unit": "Ⓜ", "hint": "Whole number in Ⓜ",
        }

    if kind == "ev_compound":
        p = _rng.randrange(15, 90, 5)
        step_w = 100 // math.gcd(p, 100)
        step_l = 100 // math.gcd(100 - p, 100)
        win = _rng.randint(max(3, 150 // step_w), max(4, 900 // step_w)) * step_w
        lose = _rng.randint(max(2, 100 // step_l), max(3, 600 // step_l)) * step_l
        ev = (p * win - (100 - p) * lose) // 100
        return {
            "prompt": f"Net EV: {p}% to gain +Ⓜ{win}, {100 - p}% to lose −Ⓜ{lose}",
            "answer": ev, "unit": "Ⓜ", "hint": "Signed whole number (e.g. 45 or -20)",
        }

    if kind == "odds_prob":
        denom = _rng.choice([4, 5, 10, 20, 25])
        w = _rng.randint(1, denom - 1)
        g = math.gcd(w, denom - w)
        a, b = (denom - w) // g, w // g
        pct = (100 * w) // denom
        return {
            "prompt": f"Odds {a}:{b} against → implied win %?",
            "answer": pct, "unit": "%", "hint": "Whole number % (e.g. 25)",
        }

    # chain % change (procedurally guaranteed exact integer)
    up = _rng.choice([10, 15, 20, 25, 30, 40, 50, 60])
    dn = _rng.choice([10, 15, 20, 25, 30, 40, 50])
    factor = (100 + up) * (100 - dn)
    step = 10000 // math.gcd(factor, 10000)
    lo_k = max(1, (100 + step - 1) // step)
    hi_k = max(lo_k, 1000 // step)
    base = _rng.randint(lo_k, hi_k) * step
    val = (base * factor) // 10000
    return {
        "prompt": f"Ⓜ{base} goes +{up}%, then −{dn}% → final value?",
        "answer": val, "unit": "Ⓜ", "hint": "Exact whole number",
    }


def next_quant_problem(rank_num, correct_so_far=0, seen=None):
    """Generate a challenging INTEGER-ONLY mental-math / EV / probability problem.
    Starts approachable at Intern / early shift, ramps smoothly, and avoids repeating prompts in the same run."""
    tier = min(6, max(1, int(rank_num)) + int(correct_so_far) // 4)
    if tier == 1:
        kinds = ["mul_easy", "div_exact", "pct", "square_easy", "ev_simple", "linear_eq_easy", "est_sqrt", "est_cbrt"]
    elif tier == 2:
        kinds = ["mul", "div_exact", "pct", "square", "factorial", "ev_simple", "odds_prob", "mod", "linear_eq", "weighted_avg", "est_sqrt", "est_cbrt"]
    elif tier <= 4:
        kinds = ["mul_hard", "pct_hard", "power", "factorial", "comb", "ev_compound", "chain", "odds_prob", "mod_hard", "diff_sq", "linear_eq", "weighted_avg", "seq_sum", "est_sqrt"]
    else:
        kinds = ["mul_boss", "pct_hard", "power_hard", "comb_hard", "ev_compound", "diff_sq", "chain", "mod_hard", "seq_sum", "weighted_avg"]

    seen_set = set(seen or ())
    prob = None
    for _ in range(25):
        prob = _gen_quant_by_kind(_rng.choice(kinds))
        if prob["prompt"] not in seen_set:
            return prob
    return prob


QUANT_FAST_SOLVE_SEC = 3.0
QUANT_FAST_BONUS_EACH = 10.0
QUANT_FAST_BONUS_MAX_PCT = 0.20


def new_quant_state(rank_num, now_ts=None):
    first = next_quant_problem(rank_num, 0)
    return {
        "rank": int(rank_num),
        "current": first,
        "seen_prompts": [first["prompt"]],
        "prompt_at": float(now_ts) if now_ts is not None else 0.0,
        "attempt": 1,
        "correct": 0,
        "retry_correct": 0,
        "wrong": 0,
        "streak": 0,
        "best_streak": 0,
        "fast_solves": 0,
    }


def _quant_metrics(state):
    """Return (eff_correct, total, acc, fast_solves) accounting for half-credit 2nd attempts and any in-flight retry."""
    c1 = int(state.get("correct", 0))
    c2 = int(state.get("retry_correct", 0))
    w = int(state.get("wrong", 0))
    # If shift ended while sitting on an unanswered 2nd attempt, count that missed 1st try as 1 wrong
    in_retry = 1 if int(state.get("attempt", 1)) == 2 else 0
    eff = c1 + 0.5 * c2
    total = c1 + c2 + w + in_retry
    acc = (eff / total) if total > 0 else 0.0
    return eff, total, acc, int(state.get("fast_solves", 0))


def grade_quant_answer(state, raw_answer, now_ts=None, skip=False):
    """Grade one Quant answer (strict integer match) with a free 2nd attempt on a miss:
      - 1st try right: +1 full credit (and fast-solve bonus if <= 3s), deal next question.
      - 1st try wrong: stay on same question (attempt -> 2) for half-credit recovery; no penalty yet.
      - 2nd try right: +0.5 credit (half accuracy back!), deal next question.
      - 2nd try wrong or skip: counts as 1 wrong total (no extra penalty for trying!), reveal answer, deal next.
    Returns dict: {outcome: 'correct'|'retry'|'recovered'|'wrong'|'skipped', correct: bool, expected: int|None,
                   is_fast: bool, attempt: int, eff_score: float}."""
    cur = state["current"]
    expected = int(cur["answer"])
    attempt = int(state.get("attempt", 1))

    if skip and attempt == 2:
        state["wrong"] = int(state.get("wrong", 0)) + 1
        state["streak"] = 0
        state["attempt"] = 1
        seen = list(state.get("seen_prompts") or [])
        nxt = next_quant_problem(state["rank"], int(state.get("correct", 0)), seen=seen)
        seen.append(nxt["prompt"])
        state["seen_prompts"] = seen[-60:]
        state["current"] = nxt
        if now_ts is not None:
            state["prompt_at"] = float(now_ts)
        eff = int(state.get("correct", 0)) + 0.5 * int(state.get("retry_correct", 0))
        return {"outcome": "skipped", "correct": False, "expected": expected, "is_fast": False, "attempt": 1, "eff_score": eff}

    cleaned = str(raw_answer or "").strip().replace(",", "").replace("Ⓜ", "").replace("$", "").replace("%", "")
    try:
        got = int(cleaned)
        ok = (got == expected)
    except ValueError:
        ok = False

    is_fast = False
    if ok and attempt == 1:
        state["correct"] = int(state.get("correct", 0)) + 1
        state["streak"] = int(state.get("streak", 0)) + 1
        state["best_streak"] = max(int(state.get("best_streak", 0)), state["streak"])
        p_at = float(state.get("prompt_at") or 0.0)
        if now_ts is not None and p_at > 0 and (float(now_ts) - p_at) <= QUANT_FAST_SOLVE_SEC:
            state["fast_solves"] = int(state.get("fast_solves", 0)) + 1
            is_fast = True
        outcome = "correct"
    elif ok and attempt == 2:
        state["retry_correct"] = int(state.get("retry_correct", 0)) + 1
        state["attempt"] = 1
        outcome = "recovered"
    elif attempt == 1:
        # Wrong on 1st try -> offer 2nd attempt on the SAME question (no extra penalty if 2nd try misses!)
        state["streak"] = 0
        state["attempt"] = 2
        eff = int(state.get("correct", 0)) + 0.5 * int(state.get("retry_correct", 0))
        return {"outcome": "retry", "correct": False, "expected": None, "is_fast": False, "attempt": 2, "eff_score": eff}
    else:
        # Wrong on 2nd try -> counts as 1 wrong total (no extra penalty), reveal answer & advance
        state["wrong"] = int(state.get("wrong", 0)) + 1
        state["streak"] = 0
        state["attempt"] = 1
        outcome = "wrong"

    seen = list(state.get("seen_prompts") or [])
    nxt = next_quant_problem(state["rank"], int(state.get("correct", 0)), seen=seen)
    seen.append(nxt["prompt"])
    state["seen_prompts"] = seen[-60:]
    state["current"] = nxt
    if now_ts is not None:
        state["prompt_at"] = float(now_ts)
    eff = int(state.get("correct", 0)) + 0.5 * int(state.get("retry_correct", 0))
    return {"outcome": outcome, "correct": ok, "expected": expected, "is_fast": is_fast, "attempt": 1, "eff_score": eff}


def _quant_curve(progress):
    """Convex pay fraction in [0.35, 1.00] of normal_pay:
    At MD (normal_pay Ⓜ700, perfect Ⓜ1,000): 50% (10/20) ≈ Ⓜ295, 75% (15/20) ≈ Ⓜ426, 95% (19/20) ≈ Ⓜ631, 100% = Ⓜ700."""
    x = max(0.0, min(1.0, float(progress)))
    return 0.35 + 0.65 * (x ** 3.2)


def quant_max_reached(state, rank_info):
    """True once the player completes the rank's max_q target at >=90% accuracy."""
    eff, total, acc, _ = _quant_metrics(state)
    if total == 0:
        return False
    max_q = int(rank_info.get("max_q", 15))
    return acc >= 0.90 and eff + 1e-9 >= max_q


def settle_quant_shift(state, rank_info):
    """Compute (payout, xp_delta, outcome, summary, is_clean) for a finished 2-minute Quant shift.
    - Absolute max (`pay`, e.g. Ⓜ1,000 at MD) is ONLY earned on a flawless run: max_q right at 100% accuracy (0 misses/retries).
    - Non-perfect runs scale on a convex curve up to `normal_pay` (e.g. Ⓜ700 at MD: 10/20 ≈ Ⓜ295, 15/20 ≈ Ⓜ426, 19/20 ≈ Ⓜ631)
      plus +Ⓜ10 per <3s fast solve (capped at +20% of normal_pay, and total non-perfect pay capped below perfect_cap)."""
    eff, total, acc, fast_solves = _quant_metrics(state)
    perfect_cap = float(rank_info["pay"])
    normal_cap = float(rank_info.get("normal_pay", round(perfect_cap * 0.70, 2)))
    quota = int(rank_info.get("quota", 9))
    pass_quota = int(rank_info.get("pass_quota", max(4, quota - 3)))
    max_q = int(rank_info.get("max_q", 15))
    score_str = f"{eff:g}/{total}"

    if eff < 4 or acc < 0.55:
        return (
            25.0, -DEMOTION_XP_PENALTY, "fired",
            f"Fired from the desk ({score_str}, {acc * 100:.0f}% acc) — HR handed you a cardboard box (-3 XP).",
            False,
        )

    is_flawless = (
        int(state.get("correct", 0)) >= max_q
        and int(state.get("wrong", 0)) == 0
        and int(state.get("retry_correct", 0)) == 0
        and int(state.get("attempt", 1)) == 1
    )
    if is_flawless:
        payout = round(perfect_cap, 2)
        flawless_out = "flawless_md" if int(rank_info.get("rank", 1)) >= 5 else "fast"
        return (
            payout, 2, flawless_out,
            f"FLAWLESS {max_q}/{max_q} (100% acc)! Max payout Ⓜ{payout:,.0f} unlocked — Jane Street just sent a signed offer (+2 XP).",
            True,
        )

    curve_frac = _quant_curve(eff / max(1.0, float(max_q)))
    if acc >= 0.90:
        acc_mult = 1.00
    elif acc >= 0.75:
        acc_mult = 0.80
    else:
        acc_mult = 0.52

    base_pay = min(normal_cap, max(35.0, normal_cap * curve_frac * acc_mult))
    fast_bonus = min(normal_cap * QUANT_FAST_BONUS_MAX_PCT, fast_solves * QUANT_FAST_BONUS_EACH)
    # Non-perfect runs are strictly capped below the flawless jackpot (max 80% of perfect_cap)
    non_perfect_ceil = round(perfect_cap * 0.80, 2)
    payout = round(min(non_perfect_ceil, base_pay + fast_bonus), 2)
    fast_txt = f" · ⚡{fast_solves} fast (+Ⓜ{fast_bonus:g})" if fast_solves else ""

    if acc >= 0.90 and eff >= quota:
        return (
            payout, 2, "fast",
            f"Crushed quota ({score_str}, {acc * 100:.0f}% acc{fast_txt})! Jane Street just viewed your profile (+2 XP).",
            True,
        )
    if acc >= 0.75 and eff >= pass_quota:
        return (
            payout, 1, "pass",
            f"Solid desk shift ({score_str}, {acc * 100:.0f}% acc{fast_txt}) — solid alpha (+1 XP).",
            False,
        )
    return (
        payout, 0, "coast",
        f"Sloppy tape ({score_str}, {acc * 100:.0f}% acc{fast_txt}) — paid Ⓜ{payout:,.2f}, no promotion credit.",
        False,
    )


# ---------------------------------------------------------------- Doctor / Surgeon (1-min ER Triage)

DOCTOR_TREATMENTS = (
    {"key": "oxygen", "label": "Oxygen",  "icon": "💨", "color": "sky"},
    {"key": "iv",     "label": "IV Drip", "icon": "💧", "color": "emerald"},
    {"key": "defib",  "label": "Defib",   "icon": "⚡", "color": "amber"},
    {"key": "meds",   "label": "Rx Meds", "icon": "💊", "color": "violet"},
)

DOCTOR_PATIENTS_POOL = [
    ("Student who drank 4 Monsters before Physics", "iv"),
    ("Trader who went all-in on a 99¢ Yes contract", "defib"),
    ("Senior suffering from acute Senioritis", "meds"),
    ("Sleepless STEM kid staring at a blank LaTeX doc", "oxygen"),
    ("Casino regular after 12 straight Mines bombs", "defib"),
    ("Athlete who forgot to hydrate before track", "iv"),
    ("Student hyperventilating before a math quiz", "oxygen"),
    ("Junior debugging a missing semicolon at 3 AM", "meds"),
    ("Broke gambler refreshing the lottery draw", "defib"),
    ("Kid who sprinted up the stairs to make first period", "oxygen"),
    ("All-nighter coder running purely on iced espresso", "iv"),
    ("Overleveraged borrower checking credit score", "meds"),
]


def new_doctor_state(rank_num):
    """Generate a high-tempo 60-second ER Triage schedule with overlapping waves, priority tiers & 2-step trauma cases.
    Demands sharp prioritization of Critical cases while keeping a fair shot at 0 Code Blues with focus."""
    r = max(1, min(5, int(rank_num)))
    n_patients = 13 + 2 * r  # 15 at Med Student -> 23 at Chief of Surgery
    keys = [t["key"] for t in DOCTOR_TREATMENTS]
    pool = list(DOCTOR_PATIENTS_POOL)
    _rng.shuffle(pool)
    patients = []
    span = 48.0
    for i in range(n_patients):
        base_t = 0.8 + (i * span / max(1, n_patients - 1))
        arrive = round(max(0.6, min(50.0, base_t + _rng.uniform(-1.6, 1.6))), 1)
        # Priority tiers give genuinely different drain speeds so you must triage Critical first!
        roll = _rng.random()
        if roll < 0.35:
            severity = "critical"
            drain = round(max(4.8, 7.2 - r * 0.42 + _rng.uniform(-0.4, 0.5)), 1)
        elif roll < 0.75:
            severity = "urgent"
            drain = round(max(6.2, 9.0 - r * 0.45 + _rng.uniform(-0.5, 0.6)), 1)
        else:
            severity = "stable"
            drain = round(max(8.0, 11.2 - r * 0.45 + _rng.uniform(-0.5, 0.7)), 1)
        # 2-step trauma cases appear frequently and ramp up with rank
        two_step = (_rng.random() < (0.30 + 0.10 * r))
        first_need = _rng.choice(keys)
        steps = [first_need]
        if two_step:
            second_need = _rng.choice([k for k in keys if k != first_need])
            steps.append(second_need)
        desc = pool[i % len(pool)][0]
        patients.append({
            "id": i + 1,
            "name": desc,
            "severity": severity,
            "steps": steps,
            "step_idx": 0,
            "need": steps[0],
            "arrive": arrive,
            "deadline": round(min(DOCTOR_SECONDS - 0.5, arrive + drain), 1),
            "status": "pending",  # pending | saved | code_blue
            "wrong_clicks": 0,
        })
    patients.sort(key=lambda p: p["arrive"])
    return {"rank": r, "patients": patients, "saved": 0, "code_blues": 0, "wrong_clicks": 0}


def doctor_shift_done(state):
    """True once every patient is handled OR malpractice (2+ Code Blues) is already reached."""
    if int(state.get("code_blues", 0)) >= 2:
        return True
    return all(p["status"] != "pending" for p in state.get("patients", []))


def treat_doctor_patient(state, patient_id, treatment, elapsed_sec):
    """Server-validated ER triage click (supports 1-step & 2-step trauma cases). Returns (ok, message)."""
    # Sweep any patients whose deadlines already elapsed so server code_blues stays in sync
    for p in state["patients"]:
        if p["status"] == "pending" and elapsed_sec > p["deadline"] + 0.8:
            p["status"] = "code_blue"
            state["code_blues"] += 1
    for p in state["patients"]:
        if p["id"] == int(patient_id):
            if p["status"] != "pending":
                return False, "Already handled."
            if elapsed_sec < p["arrive"] - 0.5:
                return False, "Patient hasn't arrived yet."
            if elapsed_sec > p["deadline"] + 0.8:
                p["status"] = "code_blue"
                state["code_blues"] += 1
                return False, "Too late — Code Blue!"
            if treatment == p["need"]:
                steps = p.get("steps") or [p["need"]]
                next_idx = int(p.get("step_idx", 0)) + 1
                if next_idx < len(steps):
                    p["step_idx"] = next_idx
                    p["need"] = steps[next_idx]
                    # Stabilizing step 1 buys +3.2s for step 2
                    p["deadline"] = round(min(DOCTOR_SECONDS - 0.5, p["deadline"] + 3.2), 1)
                    return True, f"Step 1 done — now apply {p['need'].upper()}!"
                p["status"] = "saved"
                state["saved"] += 1
                return True, f"Stabilized! ({state['saved']}/{len(state['patients'])})"
            p["wrong_clicks"] = int(p.get("wrong_clicks", 0)) + 1
            state["wrong_clicks"] = int(state.get("wrong_clicks", 0)) + 1
            p["deadline"] = round(max(elapsed_sec + 0.5, p["deadline"] - 2.5), 1)
            return False, "Wrong treatment! Stability dropped!"
    return False, "Patient not found."


def settle_doctor_shift(state, rank_info, elapsed_sec, prev_clean_shifts=0):
    """Finalize a 1-minute ER Triage shift. Any unhandled patient past deadline (or left pending at end)
    counts as a Code Blue."""
    for p in state["patients"]:
        if p["status"] == "pending":
            p["status"] = "code_blue"
            state["code_blues"] += 1
    cb = int(state["code_blues"])
    saved = int(state["saved"])
    total = len(state["patients"])
    salary = float(rank_info["pay"])

    if cb >= 2:
        return (
            0.0, -DEMOTION_XP_PENALTY, "fired",
            f"Malpractice review ({cb} Code Blues, {saved}/{total} saved) — suspended without pay (-3 XP).",
            False,
        )
    if cb == 1:
        return (
            salary, 0, "coast",
            f"Survived ER shift ({saved}/{total} saved, 1 Code Blue) — paid Ⓜ{salary:,.2f}, 0 XP.",
            False,
        )
    # 0 Code Blues -> +1 XP (+2 XP every 4th clean shift to reward focus without rushing residency)
    bonus_xp = 2 if ((prev_clean_shifts + 1) % 4 == 0) else 1
    msg = (f"Flawless ER shift ({saved}/{total} stabilized, 0 Code Blues)! "
           + (f"Earned Ⓜ{salary:,.2f}" if salary > 0 else "Unpaid med student credit")
           + f" (+{bonus_xp} XP).")
    return salary, bonus_xp, ("fast" if bonus_xp > 1 else "pass"), msg, True


# ---------------------------------------------------------------- Corporate SWE (1-hr, 5 pings @ 10,22,34,46,58m)

SWE_SENTENCES = [
    "Per my last email, please circle back before EOD.",
    "Let's take this offline and align on our core synergies.",
    "Works on my machine, closing the ticket as won't fix.",
    "Pushed straight to prod on Friday at 4:59 PM.",
    "Sorry I was on mute, can everyone see my screen now?",
    "Just a quick five minute sync that could have been a Slack.",
    "My code has no bugs, only undocumented legacy features.",
    "Refactoring the monolith before the next sprint review.",
    "Thanks for the ping, I'll put some time on your calendar.",
    "Approved with LGTM after scrolling for three seconds.",
    "Can we leverage AI to optimize this spreadsheet workflow?",
    "I'm blocked waiting on design to finalize the button color.",
    "Turning my Slack dot green so HR thinks I'm actively coding.",
    "Adding a TODO comment that will survive for six years.",
    "Let's double click on that action item next quarter.",
    "Just merged a one line fix and broke three microservices.",
]


def new_swe_state(rank_num):
    """Create a 1-hour SWE shift with 5 pings at 10, 22, 34, 46, and 58 minutes (2-min window each)."""
    picked = _rng.sample(SWE_SENTENCES, len(SWE_PING_MINUTES))
    pings = []
    for i, minute in enumerate(SWE_PING_MINUTES):
        open_s = minute * 60
        pings.append({
            "index": i,
            "minute": minute,
            "open_sec": open_s,
            "close_sec": open_s + SWE_PING_WINDOW_SECONDS,
            "sentence": picked[i],
            "done": False,
        })
    return {"rank": int(rank_num), "pings": pings, "completed": 0}


def submit_swe_ping(state, ping_index, typed_text, elapsed_sec):
    """Validate a typed SWE Slack ping inside its 2-minute window. Returns (ok, message)."""
    pings = state.get("pings", [])
    if not (0 <= int(ping_index) < len(pings)):
        return False, "Invalid ping."
    p = pings[int(ping_index)]
    if p["done"]:
        return False, "Already replied to this ping."
    # Small 5s network grace on close
    if elapsed_sec < p["open_sec"] - 2:
        return False, "That Slack ping hasn't popped up yet."
    if elapsed_sec > p["close_sec"] + 5:
        return False, "Missed the 2-minute window — your manager noticed."
    expected = " ".join(p["sentence"].strip().lower().split())
    got = " ".join(str(typed_text or "").strip().lower().split())
    if got != expected:
        return False, "Typo! Type the exact sentence shown on screen."
    p["done"] = True
    state["completed"] = sum(1 for x in pings if x["done"])
    return True, f"Ping #{p['index'] + 1} answered! ({state['completed']}/{len(pings)} done)"


def settle_swe_shift(state, rank_info):
    """Finalize a 1-hour SWE shift: flat rank salary; ping count dictates promotion track or PIP demotion."""
    done = int(state.get("completed", sum(1 for x in state.get("pings", []) if x.get("done"))))
    total = len(state.get("pings", [])) or 5
    salary = float(rank_info["pay"])
    if done <= 1:
        return (
            25.0, -DEMOTION_XP_PENALTY, "fired",
            f"Put on a PIP ({done}/{total} Slack pings answered) — Ⓜ25 severance & demoted (-3 XP).",
            False,
        )
    if done == 2:
        return (
            salary, 0, "coast",
            f"Quietly coasting ({done}/{total} pings) — paid Ⓜ{salary:,.2f}, 0 promotion XP.",
            False,
        )
    if done >= total:
        return (
            salary, 2, "fast",
            f"Exceeds Expectations ({done}/{total} pings)! Paid Ⓜ{salary:,.2f} & fast-tracked (+2 XP).",
            True,
        )
    return (
        salary, 1, "pass",
        f"Meets Expectations ({done}/{total} pings) — paid Ⓜ{salary:,.2f} (+1 XP).",
        False,
    )
