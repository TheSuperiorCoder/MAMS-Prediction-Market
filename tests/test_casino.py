import json
import os
import re
import sys
import tempfile
from fractions import Fraction
from itertools import product

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ["MAMS_DB"] = os.path.join(tempfile.mkdtemp(), "test_casino.db")

import app as appmod  # noqa: E402
import casino  # noqa: E402


@pytest.fixture
def env(monkeypatch, tmp_path):
    old_db = appmod.DB_PATH
    appmod.DB_PATH = str(tmp_path / "casino.db")
    monkeypatch.setattr(appmod, "OWNER_USERNAME", "")
    monkeypatch.delenv("MAMS_CASINO", raising=False)
    appmod.init_db()
    appmod.app.config["TESTING"] = True
    appmod.clear_rate_limits()
    try:
        yield appmod.app.test_client()
    finally:
        appmod.DB_PATH = old_db


def csrf(resp):
    return re.search(r'name="csrf_token" value="([0-9a-f]+)"', resp.get_data(as_text=True)).group(1)


def make_user(name, balance=1000.0, is_admin=0):
    db = appmod.connect()
    cur = db.execute(
        "INSERT INTO users (username, password_hash, balance, is_admin, created_at, email, email_verified) "
        "VALUES (?, ?, ?, ?, ?, ?, 1)",
        (name, appmod.generate_password_hash("secret1"), balance, is_admin, appmod.now_str(), f"{name}@example.com"),
    )
    db.commit()
    db.close()
    return cur.lastrowid


def login(client, username):
    r = client.get("/login")
    return client.post("/login", data={"username": username, "password": "secret1", "csrf_token": csrf(r)},
                       follow_redirects=True)


def balance(db, uid):
    return db.execute("SELECT balance FROM users WHERE id = ?", (uid,)).fetchone()["balance"]


def rig(monkeypatch, *cards):
    """Make the next shoe deal `cards` in this order (player, dealer, player, dealer, then any hits)."""
    monkeypatch.setattr(casino, "new_shoe", lambda: list(reversed(cards)))


# ---------------------------------------------------------------- slots

def test_slots_pay_back_less_than_is_bet():
    total = sum(w for _, w, _ in casino.SLOT_SYMBOLS.values())
    ev = hit = Fraction(0)
    for reels in product(casino.SLOT_SYMBOLS, repeat=3):
        p = Fraction(1)
        for k in reels:
            p *= Fraction(casino.SLOT_SYMBOLS[k][1], total)
        m = casino.slot_multiplier(reels)
        ev += p * m
        hit += p if m else 0
    assert 0.9 < ev < 0.97   # the house keeps a small edge
    assert 0.3 < hit < 0.45  # but something wins fairly often


def test_slot_spin_moves_the_right_money(env, monkeypatch):
    uid = make_user("alice")
    db = appmod.connect()
    monkeypatch.setattr(casino, "spin_reels", lambda: ["seven", "seven", "seven"])
    row = appmod.play_slots(db, uid, 10)
    assert row["payout"] == 1500.0 and balance(db, uid) == 2490.0
    monkeypatch.setattr(casino, "spin_reels", lambda: ["lemon", "bell", "star"])
    appmod.play_slots(db, uid, 10)
    assert balance(db, uid) == 2480.0
    kinds = [r["kind"] for r in db.execute("SELECT kind FROM activity WHERE user_id = ?", (uid,))]
    assert kinds == ["casino"] * 3  # bet + win, then bet
    db.close()


@pytest.mark.parametrize("bet", [0, -5, 0.001, 1000.01, float("nan"), float("inf")])
def test_bet_limits(env, bet):
    uid = make_user("alice")
    db = appmod.connect()
    with pytest.raises(appmod.TradeError):
        appmod.play_slots(db, uid, bet)
    assert balance(db, uid) == 1000.0
    db.close()


def test_borrowed_money_can_be_gambled(env, monkeypatch):
    lender, uid = make_user("lender"), make_user("alice", balance=50.0)
    db = appmod.connect()
    db.execute("INSERT INTO loans (lender_id, borrower_id, principal, rate, days, owed, status, created_at) "
               "VALUES (?, ?, 40, 5, 7, 40, 'active', ?)", (lender, uid, appmod.now_str()))
    db.commit()
    monkeypatch.setattr(casino, "spin_reels", lambda: ["lemon", "bell", "star"])
    appmod.play_slots(db, uid, 50)  # Ⓜ40 of the Ⓜ50 is borrowed
    with pytest.raises(appmod.TradeError, match="need"):
        appmod.play_slots(db, uid, 1000)
    db.execute("UPDATE users SET balance = 100 WHERE id = ?", (uid,))
    db.commit()
    for start in (lambda: appmod.start_mines(db, uid, 100.0, 5), lambda: appmod.start_hilo(db, uid, 100.0)):
        start()  # every game takes borrowed money
        db.execute("UPDATE users SET balance = 100 WHERE id = ?", (uid,))
        db.commit()
    db.close()


# ---------------------------------------------------------------- blackjack

def test_blackjack_pays_three_to_two(env, monkeypatch):
    uid = make_user("alice")
    rig(monkeypatch, "A♠", "9♥", "K♦", "7♣")
    db = appmod.connect()
    row = appmod.start_blackjack(db, uid, 100)
    assert row["status"] == "done" and row["result"] == "blackjack" and row["payout"] == 250.0
    assert balance(db, uid) == 1150.0
    db.close()


def test_dealer_blackjack_ends_the_hand(env, monkeypatch):
    uid = make_user("alice")
    rig(monkeypatch, "10♠", "A♥", "9♦", "K♣")
    db = appmod.connect()
    row = appmod.start_blackjack(db, uid, 100)
    assert row["result"] == "lose" and balance(db, uid) == 900.0
    db.close()


def test_hit_stand_and_dealer_draws_to_17(env, monkeypatch):
    uid = make_user("alice")
    # you 5+6, dealer 10+6; you hit a 9 (20) and stand; dealer draws 2 (18) and stops
    rig(monkeypatch, "5♠", "10♥", "6♦", "6♣", "9♠", "2♥", "K♠")
    db = appmod.connect()
    appmod.start_blackjack(db, uid, 50)
    row = appmod.blackjack_action(db, uid, "hit")
    assert row["status"] == "open"
    row = appmod.blackjack_action(db, uid, "stand")
    state = json.loads(row["state"])
    assert state["dealer"] == ["10♥", "6♣", "2♥"]
    assert row["result"] == "win" and balance(db, uid) == 1050.0
    db.close()


def test_bust_loses_without_dealer_drawing(env, monkeypatch):
    uid = make_user("alice")
    rig(monkeypatch, "10♠", "5♥", "6♦", "2♣", "K♠", "9♥")
    db = appmod.connect()
    appmod.start_blackjack(db, uid, 50)
    row = appmod.blackjack_action(db, uid, "hit")
    assert row["result"] == "lose" and len(json.loads(row["state"])["dealer"]) == 2
    assert balance(db, uid) == 950.0
    db.close()


def test_double_down(env, monkeypatch):
    uid = make_user("alice")
    rig(monkeypatch, "6♠", "10♥", "5♦", "7♣", "10♠")  # 11, double, draw 10 = 21; dealer stands on 17
    db = appmod.connect()
    appmod.start_blackjack(db, uid, 100)
    row = appmod.blackjack_action(db, uid, "double")
    assert row["bet"] == 200.0 and row["result"] == "win" and row["payout"] == 400.0
    assert balance(db, uid) == 1200.0
    with pytest.raises(appmod.TradeError):
        appmod.blackjack_action(db, uid, "hit")  # the hand is over
    db.close()


def test_push_and_one_hand_at_a_time(env, monkeypatch):
    uid = make_user("alice")
    rig(monkeypatch, "10♠", "10♥", "8♦", "8♣")
    db = appmod.connect()
    appmod.start_blackjack(db, uid, 100)
    with pytest.raises(appmod.TradeError, match="Finish"):
        appmod.start_blackjack(db, uid, 100)
    assert appmod.net_worths(db)[uid] == 1000.0  # the open hand counts at its bet
    row = appmod.blackjack_action(db, uid, "stand")
    assert row["result"] == "push" and balance(db, uid) == 1000.0
    db.close()


def test_page_never_shows_the_hidden_card(env, monkeypatch):
    make_user("alice")
    rig(monkeypatch, "10♠", "Q♥", "8♦", "7♣")
    login(env, "alice")
    page = env.get("/casino")
    env.post("/casino/blackjack/deal", data={"csrf_token": csrf(page), "bet": "25"})
    html = env.get("/casino").get_data(as_text=True)
    assert "Q<small>♥" in html and "Face-down card" in html
    assert "7<small>♣" not in html and "7♣" not in html
    html = env.post("/casino/blackjack/stand", data={"csrf_token": csrf(page)}, follow_redirects=True).get_data(as_text=True)
    assert "7<small>♣" in html and "You win" in html  # your 18 beats the dealer's 17
    db = appmod.connect()
    assert db.execute("SELECT result FROM casino_games").fetchone()["result"] == "win"
    db.close()


def test_routes_and_admin_switch(env, monkeypatch):
    make_user("admin", is_admin=1)
    uid = make_user("alice")
    monkeypatch.setattr(casino, "spin_reels", lambda: ["cherry", "cherry", "lemon"])
    login(env, "alice")
    page = env.get("/casino")
    assert page.status_code == 200 and 'href="/casino"' in page.get_data(as_text=True)
    html = env.post("/casino/slots", data={"csrf_token": csrf(page), "bet": "10"}, follow_redirects=True).get_data(as_text=True)
    assert "Won Ⓜ20.00" in html
    assert env.post("/admin/casino", data={"csrf_token": csrf(page)}).status_code == 403

    login(env, "admin")
    adm = env.get("/admin")
    env.post("/admin/casino", data={"csrf_token": csrf(adm)})
    login(env, "alice")
    page = env.get("/casino")
    assert "The casino is closed" in page.get_data(as_text=True)
    html = env.post("/casino/slots", data={"csrf_token": csrf(page), "bet": "10"}, follow_redirects=True).get_data(as_text=True)
    assert "casino is closed" in html
    db = appmod.connect()
    assert balance(db, uid) == 1010.0
    db.close()


def test_deleting_an_account_removes_its_games(env, monkeypatch):
    uid = make_user("alice")
    rig(monkeypatch, "10♠", "10♥", "8♦", "8♣")
    db = appmod.connect()
    appmod.start_blackjack(db, uid, 10)
    appmod.delete_account(db, uid)
    assert db.execute("SELECT COUNT(*) FROM casino_games").fetchone()[0] == 0
    db.close()


def test_casino_losses_go_into_the_lottery_pot(env, monkeypatch):
    uid = make_user("alice")
    db = appmod.connect()
    pot = lambda: db.execute("SELECT pot, casino_inflows FROM lottery_draws WHERE status = 'open'").fetchone()
    start = pot()["pot"]
    monkeypatch.setattr(casino, "spin_reels", lambda: ["lemon", "bell", "star"])
    appmod.play_slots(db, uid, 10)                       # house +10 (net +10 -> pot +10)
    monkeypatch.setattr(casino, "spin_reels", lambda: ["cherry", "bell", "star"])
    appmod.play_slots(db, uid, 10)                       # bet back: net still +10
    monkeypatch.setattr(casino, "spin_reels", lambda: ["cherry", "cherry", "cherry"])
    appmod.play_slots(db, uid, 10)                       # player wins 40 (house -30 -> net -20, pot stays +10)
    rig(monkeypatch, "10♠", "10♥", "6♦", "9♣")
    appmod.start_blackjack(db, uid, 35)
    appmod.blackjack_action(db, uid, "stand")            # 16 vs 19: house +35 (net +15 -> pot +5 more = +15 total)
    assert pot()["pot"] == start + 15 and pot()["casino_inflows"] == 15
    db.close()


def test_no_bet_size_limit(env, monkeypatch):
    uid = make_user("alice", balance=5000.0)
    db = appmod.connect()
    monkeypatch.setattr(casino, "spin_reels", lambda: ["lemon", "lemon", "lemon"])
    appmod.play_slots(db, uid, 5000)            # the whole balance
    assert balance(db, uid) == 40000.0
    appmod.play_slots(db, uid, 0.01)            # and a single cent
    assert balance(db, uid) == 40000.07
    db.close()


def test_bet_boxes_start_at_the_last_bet(env, monkeypatch):
    make_user("alice")
    login(env, "alice")
    page = env.get("/casino")
    assert page.get_data(as_text=True).count('name="bet"') == 6 and 'value="10"' in page.get_data(as_text=True)
    monkeypatch.setattr(casino, "spin_reels", lambda: ["lemon", "bell", "star"])
    env.post("/casino/slots", data={"csrf_token": csrf(page), "bet": "12.5"})
    rig(monkeypatch, "6♠", "10♥", "5♦", "7♣", "10♠")
    env.post("/casino/blackjack/deal", data={"csrf_token": csrf(page), "bet": "40"})
    env.post("/casino/blackjack/double", data={"csrf_token": csrf(page)})  # a doubled hand still remembers 40
    html = env.get("/casino").get_data(as_text=True)
    assert 'value="12.5"' in html and 'value="40"' in html


def test_in_page_spin_returns_json(env, monkeypatch):
    make_user("alice")
    login(env, "alice")
    page = env.get("/casino")
    monkeypatch.setattr(casino, "spin_reels", lambda: ["bell", "bell", "bell"])
    hdr = {"X-Requested-With": "fetch"}
    res = env.post("/casino/slots", data={"csrf_token": csrf(page), "bet": "10"}, headers=hdr).get_json()
    assert res["ok"] and res["payout"] == 150.0 and res["balance_from"] == 1000.0 and res["balance"] == 1140.0
    assert [strip[-2] for strip in res["strips"]] == ["🔔"] * 3  # each reel stops on the result
    assert "Won Ⓜ150.00" in res["message"]
    res = env.post("/casino/slots", data={"csrf_token": csrf(page), "bet": "5000"}, headers=hdr).get_json()
    assert not res["ok"] and "need" in res["error"]
    assert "Won" not in env.get("/casino").get_data(as_text=True)  # nothing left over to replay on the next load


# ---------------------------------------------------------------- plinko & mines

def test_plinko_rtp_and_play(env, monkeypatch):
    import math
    probs = [math.comb(casino.PLINKO_ROWS, k) / (2 ** casino.PLINKO_ROWS) for k in range(casino.PLINKO_ROWS + 1)]
    for risk, mults in casino.PLINKO_TABLES.items():
        ev = sum(p * m for p, m in zip(probs, mults))
        assert 0.85 <= ev <= 0.95, f"{risk} RTP {ev:.4f} out of range"

    make_user("alice")
    login(env, "alice")
    page = env.get("/casino")
    monkeypatch.setattr(casino, "drop_plinko", lambda risk="medium": ([0] * 8, 0, casino.PLINKO_TABLES[risk][0]))
    res = env.post("/casino/plinko", data={"csrf_token": csrf(page), "bet": "10", "risk": "high"},
                   headers={"X-Requested-With": "fetch"}).get_json()
    assert res["ok"] and res["bucket"] == 0 and res["mult"] == 30 and res["payout"] == 300.0
    assert res["balance"] == 1290.0


def test_mines_hidden_until_done_and_cashout(env, monkeypatch):
    make_user("alice")
    login(env, "alice")
    page = env.get("/casino")
    tok = csrf(page)
    hdr = {"X-Requested-With": "fetch"}
    monkeypatch.setattr(casino, "new_mines_board", lambda mc: {"mines": [0, 1, 2, 3, 4], "revealed": [], "mine_count": 5})

    r1 = env.post("/casino/mines/start", data={"csrf_token": tok, "bet": "100", "mines": "5"}, headers=hdr).get_json()
    assert r1["ok"] and r1["mines"] == [] and not r1["done"] and not r1["can_cashout"]
    assert r1["balance"] == 900.0

    # Open mines game still counts in net worth
    db = appmod.connect()
    uid = db.execute("SELECT id FROM users WHERE username = 'alice'").fetchone()["id"]
    assert appmod.net_worths(db)[uid] == 1000.0
    db.close()

    # Reveal two safe tiles (5 and 6)
    r2 = env.post("/casino/mines/reveal", data={"csrf_token": tok, "tile": "5"}, headers=hdr).get_json()
    assert r2["ok"] and r2["mines"] == [] and r2["can_cashout"] and r2["mult"] > 1.0
    r3 = env.post("/casino/mines/reveal", data={"csrf_token": tok, "tile": "6"}, headers=hdr).get_json()
    assert r3["ok"] and r3["mult"] > r2["mult"]

    # Cash out
    r4 = env.post("/casino/mines/cashout", data={"csrf_token": tok}, headers=hdr).get_json()
    assert r4["ok"] and r4["done"] and r4["result"] == "win"
    assert r4["mines"] == [0, 1, 2, 3, 4]
    assert r4["payout"] > 100.0

    # Start another board and hit a mine (tile 0)
    r5 = env.post("/casino/mines/start", data={"csrf_token": tok, "bet": "50", "mines": "5"}, headers=hdr).get_json()
    assert r5["ok"]
    r6 = env.post("/casino/mines/reveal", data={"csrf_token": tok, "tile": "0"}, headers=hdr).get_json()
    assert r6["ok"] and r6["done"] and r6["result"] == "lose" and r6["hit"] == 0 and r6["payout"] == 0


def test_big_win_banner_over_10x_and_expiry(env, monkeypatch):
    alice = make_user("alice")
    bob = make_user("bob")
    db = appmod.connect()

    # 8x does NOT trigger the >10x banner
    monkeypatch.setattr(casino, "spin_reels", lambda: ["lemon", "lemon", "lemon"])
    appmod.play_slots(db, alice, 10)
    assert "big-win-banner" not in env.get("/").get_data(as_text=True)

    # 30x (star) DOES trigger the banner sitewide
    monkeypatch.setattr(casino, "spin_reels", lambda: ["star", "star", "star"])
    appmod.play_slots(db, alice, 10)
    html1 = env.get("/").get_data(as_text=True)
    assert "big-win-banner" in html1 and "alice" in html1 and "30×" in html1

    # Another >10x win (30x Plinko by bob) replaces it
    monkeypatch.setattr(casino, "drop_plinko", lambda risk="medium": ([0] * 8, 0, 30))
    appmod.play_plinko(db, bob, 10, risk="high")
    html2 = env.get("/").get_data(as_text=True)
    assert "bob" in html2 and "30×" in html2 and "alice" not in html2

    # Once expired (>24h), banner disappears automatically
    appmod.set_setting(db, "big_win_banner", json.dumps({"text": "old", "expires_at": "2020-01-01 00:00:00"}))
    assert "big-win-banner" not in env.get("/").get_data(as_text=True)
    db.close()


def test_hilo_rtp_streak_cashout_and_loss(env, monkeypatch):
    # Every rank's Hi-Lo options have ~90% RTP (0.85 <= p * mult <= 0.91)
    for r in casino.RANKS:
        opts = casino.hilo_options(r + "♠")
        for _, (_, mult, prob) in opts.items():
            assert 0.85 <= mult * prob <= 0.91

    make_user("alice")
    login(env, "alice")
    page = env.get("/casino")
    tok = csrf(page)
    hdr = {"X-Requested-With": "fetch"}

    draws = iter(["A♠", "A♥", "9♦", "2♣"])  # Ace -> Same (11.7x!) -> Cashout; then 9 -> High -> 2 (lose)
    monkeypatch.setattr(casino, "draw_hilo_card", lambda: next(draws))

    r1 = env.post("/casino/hilo/start", data={"csrf_token": tok, "bet": "10"}, headers=hdr).get_json()
    assert r1["ok"] and not r1["done"] and not r1["can_cashout"] and r1["balance"] == 990.0

    # Open Hi-Lo game counts in net worth
    db = appmod.connect()
    uid = db.execute("SELECT id FROM users WHERE username = 'alice'").fetchone()["id"]
    assert appmod.net_worths(db)[uid] == 1000.0
    db.close()

    # Guess Same on Ace -> 11.7x!
    r2 = env.post("/casino/hilo/guess", data={"csrf_token": tok, "choice": "same"}, headers=hdr).get_json()
    assert r2["ok"] and not r2["done"] and r2["can_cashout"] and r2["mult"] == 11.7

    # Cash out -> Ⓜ117.00 + triggers >10x Big Win banner!
    r3 = env.post("/casino/hilo/cashout", data={"csrf_token": tok}, headers=hdr).get_json()
    assert r3["ok"] and r3["done"] and r3["payout"] == 117.0
    assert "big-win-banner" in env.get("/").get_data(as_text=True)

    # Start again (9♦), guess High, draw 2♣ -> lose
    r4 = env.post("/casino/hilo/start", data={"csrf_token": tok, "bet": "20"}, headers=hdr).get_json()
    assert r4["ok"]
    r5 = env.post("/casino/hilo/guess", data={"csrf_token": tok, "choice": "high"}, headers=hdr).get_json()
    assert r5["ok"] and r5["done"] and r5["result"] == "lose" and r5["payout"] == 0


def test_tower_climb_cashout_and_secret_unlocks(env, monkeypatch):
    make_user("alice", balance=1000.0)
    login(env, "alice")
    page = env.get("/casino")
    tok = csrf(page)
    hdr = {"X-Requested-With": "fetch"}

    # Bomb is always door 2 on every row
    monkeypatch.setattr(casino, "new_tower_board", lambda mode="easy": {
        "mode": mode, "rows": [[2] for _ in range(casino.TOWER_ROWS)], "picks": [], "row": 0
    })

    # Start Tower (Easy, Ⓜ10)
    r1 = env.post("/casino/tower/start", data={"csrf_token": tok, "bet": "10", "mode": "easy"}, headers=hdr).get_json()
    assert r1["ok"] and r1["rows"] == [] and not r1["done"] and not r1["can_cashout"]

    # Climb all 8 rows picking door 0 (safe) -> auto-wins at row 8 & unlocks secret_tower_top!
    for idx in range(casino.TOWER_ROWS):
        rk = env.post("/casino/tower/pick", data={"csrf_token": tok, "door": "0"}, headers=hdr).get_json()
        assert rk["ok"]
    assert rk["done"] and rk["result"] == "win" and rk["row"] == 8 and rk["mult"] > 10.0
    assert "big-win-banner" in env.get("/").get_data(as_text=True)

    # Also test hitting a bomb on row 1
    r_bad = env.post("/casino/tower/start", data={"csrf_token": tok, "bet": "10", "mode": "easy"}, headers=hdr).get_json()
    assert r_bad["ok"]
    r_boom = env.post("/casino/tower/pick", data={"csrf_token": tok, "door": "2"}, headers=hdr).get_json()
    assert r_boom["ok"] and r_boom["done"] and r_boom["result"] == "lose" and r_boom["hit"] == [0, 2]

    # Verify secret_tower_top unlocked on /profile
    db = appmod.connect()
    uid = db.execute("SELECT id FROM users WHERE username = 'alice'").fetchone()["id"]
    got = appmod.unlocked_achievements(db, uid)
    assert "secret_tower_top" in got
    db.close()
    assert "Tower Climber" in env.get("/profile").get_data(as_text=True)


def test_one_open_game_of_each_kind_at_once(env):
    uid = make_user("alice")
    db = appmod.connect()
    appmod.start_mines(db, uid, 10.0, 5)
    appmod.start_hilo(db, uid, 10.0)        # a Mines board being open doesn't block other games
    appmod.start_tower(db, uid, 10.0)
    assert appmod.net_worths(db)[uid] == 1000.0  # open games count at their bets
    appmod.start_blackjack(db, uid, 10.0)
    with pytest.raises(appmod.TradeError):
        appmod.start_mines(db, uid, 10.0, 5)  # but only one board of the same game
    db.close()
