import os
import re
import sys
import tempfile
from datetime import datetime, timedelta

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ["MAMS_DB"] = os.path.join(tempfile.mkdtemp(), "test_lottery.db")

import credit  # noqa: E402
import app as appmod  # noqa: E402


@pytest.fixture
def env(monkeypatch, tmp_path):
    old_db = appmod.DB_PATH
    appmod.DB_PATH = str(tmp_path / "lottery.db")
    monkeypatch.setattr(appmod, "OWNER_USERNAME", "")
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
    uid = cur.lastrowid
    appmod.log_activity(db, uid, "signup", balance, None, "Starting balance")
    db.commit()
    db.close()
    return uid


def login(client, name):
    tok = csrf(client.get("/login"))
    client.post("/login", data={"csrf_token": tok, "username": name, "password": "secret1"})


def test_combinatorics_exact_counts():
    assert len(appmod.LOTTERY_ALL_CODES) == 336
    win = "472"
    counts = {"jackpot": 0, "match1000": 0, "match100": 0, "none": 0}
    for c in appmod.LOTTERY_ALL_CODES:
        tier, share = appmod.score_lottery_ticket(c, win)
        counts[tier] += 1
        assert share == appmod.LOTTERY_TIER_SHARES.get(tier, 0.0)
    assert counts == {"jackpot": 1, "match1000": 5, "match100": 150, "none": 180}
    assert sum(appmod.LOTTERY_TIER_SHARES.values()) == pytest.approx(1.0)

def test_next_draw_is_friday_245pm():
    # Monday -> same week Friday 14:45
    mon = datetime(2026, 12, 7, 10, 0, 0)
    nxt = appmod.next_lottery_draw_dt(mon)
    assert nxt.weekday() == 4
    assert (nxt.hour, nxt.minute, nxt.second) == (14, 45, 0)
    assert nxt.date() == datetime(2026, 12, 11).date()
    # Friday 14:45 -> next week Friday 14:45
    fri_exact = datetime(2026, 12, 11, 14, 45, 0)
    nxt2 = appmod.next_lottery_draw_dt(fri_exact)
    assert nxt2.date() == datetime(2026, 12, 18).date()


def test_buy_tickets_global_uniqueness_cap_sellout_and_net_worth(env):
    alice = make_user("alice", 200000.0)
    bob = make_user("bob", 200000.0)
    carol = make_user("carol", 200000.0)
    dave = make_user("dave", 200000.0)
    db = appmod.connect()

    # Net worth values each open ticket at half what it cost (its sell-back value).
    nw_before = appmod.net_worths(db)[alice]
    codes_a = appmod.buy_lottery_tickets(db, alice, 100)
    assert len(codes_a) == 100
    assert len(set(codes_a)) == 100
    paid = db.execute("SELECT SUM(price) FROM lottery_tickets WHERE user_id = ?", (alice,)).fetchone()[0]
    assert paid == pytest.approx(sum(appmod.lottery_price_schedule(0.0, 0, 100)))
    assert db.execute("SELECT balance FROM users WHERE id = ?", (alice,)).fetchone()[0] == pytest.approx(200000.0 - paid)
    nw_after = appmod.net_worths(db)[alice]
    assert nw_after == pytest.approx(nw_before - paid / 2, abs=0.5)

    # Per-user weekly limit is 100
    with pytest.raises(appmod.TradeError, match="100"):
        appmod.buy_lottery_tickets(db, alice, 1)

    # Bob and Carol buy 100 each -> all distinct!
    codes_b = appmod.buy_lottery_tickets(db, bob, 100)
    codes_c = appmod.buy_lottery_tickets(db, carol, 100)
    assert len(set(codes_a) | set(codes_b) | set(codes_c)) == 300

    # Dave buys remaining 36 -> sold out at 336!
    with pytest.raises(appmod.TradeError, match="Only 36"):
        appmod.buy_lottery_tickets(db, dave, 37)
    codes_d = appmod.buy_lottery_tickets(db, dave, 36)
    assert len(set(codes_a) | set(codes_b) | set(codes_c) | set(codes_d)) == 336
    with pytest.raises(appmod.TradeError, match="sold out"):
        appmod.buy_lottery_tickets(db, dave, 1)
    db.close()


def test_loan_ratio_is_5x_and_cannot_spend_borrowed_money_on_lottery(env):
    assert appmod.LOAN_CREDIT_RATIO == 5.0
    assert credit.DEFAULTS["limit_ratio"] == 5.0
    lender = make_user("lender", 1000.0)
    borrower = make_user("borrower", 40.0)
    db = appmod.connect()
    lid = appmod.offer_loan(db, lender, "borrower", 160.0, 0.0, 7)
    appmod.accept_loan(db, lid, borrower)
    # Borrower now has Ⓜ200 cash, owes Ⓜ160 -> only Ⓜ40 own cash -> cannot buy even a half-price Ⓜ50 ticket.
    with pytest.raises(appmod.TradeError, match="borrowed money"):
        appmod.buy_lottery_tickets(db, borrower, 1)
    db.close()


def test_uncollected_late_fees_feed_the_pot_but_leftover_pots_go_to_winners(env):
    alice = make_user("alice", 1000.0)
    bob = make_user("bob", 1000.0)
    db = appmod.connect()
    pot0 = appmod.ensure_open_lottery_draw(db)["pot"]

    # Market with no creator closing in 10 minutes -> the late trading fee has nobody to go to: lottery pot
    soon = (datetime.now() + timedelta(minutes=10)).strftime("%Y-%m-%d %H:%M:%S")
    mid = appmod.create_market(db, "Quick?", "Resolves YES if quick test passes.", "Other",
                               soon, ["Yes", "No"], appmod.market_b(2), None)
    yes_id, no_id = [o["id"] for o in appmod.get_outcomes(db, mid)]
    appmod.execute_trade(db, alice, mid, yes_id, "buy", 100.0)
    appmod.execute_trade(db, bob, mid, no_id, "buy", 100.0)
    pot1 = appmod.ensure_open_lottery_draw(db)["pot"]
    assert pot1 > pot0

    # The market's leftover pot still goes to its winners, not the lottery
    leftover, _ = appmod.leftover_and_weights(db, mid, yes_id)
    assert leftover > 0
    appmod.resolve_market(db, mid, yes_id)
    assert appmod.ensure_open_lottery_draw(db)["pot"] == pytest.approx(pot1)
    assert db.execute("SELECT leftover_paid FROM markets WHERE id = ?", (mid,)).fetchone()[0] > 0
    db.close()

def test_draw_rollover_and_jackpot_banner_and_last_week_ui(env):
    alice = make_user("alice", 5000.0)
    bob = make_user("bob", 5000.0)
    db = appmod.connect()
    assert appmod.ensure_open_lottery_draw(db)["pot"] == 0.0   # no money from nowhere
    codes_a = appmod.buy_lottery_tickets(db, alice, 5)
    draw1 = appmod.ensure_open_lottery_draw(db)
    pot1 = sum(appmod.lottery_price_schedule(0.0, 0, 5))  # 100, 103, 106, 109, 112: dearer the more you hold
    assert pot1 == pytest.approx(530.0)
    assert draw1["pot"] == pytest.approx(pot1)

    # A winning code nobody holds: every prize rolls over in full, no banner
    miss = next(c for c in appmod.LOTTERY_ALL_CODES if c not in codes_a
                and all(appmod.score_lottery_ticket(a, c)[0] == "none" for a in codes_a))
    res1 = appmod.settle_due_lottery(db, force_draw_id=draw1["id"], winning_code=miss)
    assert res1["winners"] == [] and res1["other_paid"] == 0 and res1["next_pot"] == pytest.approx(pot1)
    assert appmod.get_setting(db, "lottery_banner") == ""
    draw2 = appmod.ensure_open_lottery_draw(db)
    assert draw2["pot"] == pytest.approx(pot1)

    # Now Bob buys tickets and hits the exact Jackpot: 60% of the pot
    codes_b = appmod.buy_lottery_tickets(db, bob, 3)
    pot2 = pot1 + sum(appmod.lottery_price_schedule(pot1, 0, 3))
    hit = codes_b[0]
    bob_before = db.execute("SELECT balance FROM users WHERE id = ?", (bob,)).fetchone()[0]
    res2 = appmod.settle_due_lottery(db, force_draw_id=draw2["id"], winning_code=hit)
    assert res2["winners"] == ["bob"]
    assert res2["jackpot_paid"] == pytest.approx(0.60 * pot2, abs=0.01)
    bob_after = db.execute("SELECT balance FROM users WHERE id = ?", (bob,)).fetchone()[0]
    assert bob_after >= bob_before + res2["jackpot_paid"]
    assert "bob" in appmod.get_setting(db, "lottery_banner")
    # whatever wasn't paid out rolls over; nothing is added
    draw3 = appmod.ensure_open_lottery_draw(db)
    assert draw3["pot"] == pytest.approx(pot2 - res2["jackpot_paid"] - res2["other_paid"])
    # Activity log has lottery entries for Bob
    act = db.execute("SELECT COUNT(*) FROM activity WHERE user_id = ? AND kind = 'lottery'", (bob,)).fetchone()[0]
    assert act >= 2
    db.close()

    # Check UI: sitewide banner shows on home, and /lottery shows last week's winning number & Bob's results
    login(env, "bob")
    home = env.get("/")
    assert b"weekly lottery jackpot" in home.data
    page = env.get("/lottery")
    assert page.status_code == 200
    assert b"Last week" in page.data
    assert b"JACKPOT" in page.data


def test_admin_pot_adjust_and_cancel_ticket(env):
    admin = make_user("admin", 1000.0, is_admin=1)
    alice = make_user("alice", 1000.0)
    db = appmod.connect()
    codes = appmod.buy_lottery_tickets(db, alice, 1)
    tid = db.execute("SELECT id FROM lottery_tickets WHERE user_id = ?", (alice,)).fetchone()[0]
    db.close()

    login(env, "admin")
    tok = csrf(env.get("/lottery"))

    # Boost the pot by 500 (100 from the ticket -> 600)
    r = env.post("/admin/lottery/adjust", data={"csrf_token": tok, "amount": "500", "reason": "boost"},
                 follow_redirects=True)
    assert r.status_code == 200
    db = appmod.connect()
    assert appmod.ensure_open_lottery_draw(db)["pot"] == pytest.approx(600.0)
    db.close()

    # Cancel Alice's open ticket -> refunds Ⓜ100 and subtracts Ⓜ100 from pot (600 -> 500)
    tok = csrf(env.get("/lottery"))
    r2 = env.post(f"/admin/lottery/tickets/{tid}/cancel", data={"csrf_token": tok}, follow_redirects=True)
    assert r2.status_code == 200
    db = appmod.connect()
    assert db.execute("SELECT balance FROM users WHERE id = ?", (alice,)).fetchone()[0] == pytest.approx(1000.0)
    assert appmod.ensure_open_lottery_draw(db)["pot"] == pytest.approx(500.0)
    assert db.execute("SELECT status FROM lottery_tickets WHERE id = ?", (tid,)).fetchone()[0] == "cancelled"
    db.close()


def test_sell_ticket_for_50_and_admin_early_draw_and_prize_order(env):
    admin = make_user("admin", 5000.0, is_admin=1)
    alice = make_user("alice", 1000.0)
    bob = make_user("bob", 1000.0)
    db = appmod.connect()

    # Alice buys 1 ticket (Ⓜ100), net worth drops by Ⓜ50; selling it back for Ⓜ50 keeps net worth flat and leaves Ⓜ50 in pot.
    codes = appmod.buy_lottery_tickets(db, alice, 1)
    tid = db.execute("SELECT id FROM lottery_tickets WHERE user_id = ?", (alice,)).fetchone()[0]
    nw_holding = appmod.net_worths(db)[alice]
    db.close()

    login(env, "alice")
    tok = csrf(env.get("/lottery"))
    r = env.post(f"/lottery/tickets/{tid}/sell", data={"csrf_token": tok}, follow_redirects=True)
    assert r.status_code == 200
    assert b"50.00" in r.data

    db = appmod.connect()
    assert db.execute("SELECT balance FROM users WHERE id = ?", (alice,)).fetchone()[0] == pytest.approx(950.0)
    assert appmod.net_worths(db)[alice] == pytest.approx(nw_holding)
    assert appmod.ensure_open_lottery_draw(db)["pot"] == pytest.approx(50.0)

    # Each tier gets its share of the pot, split among its tickets, and never more than the pot in total.
    draw = appmod.ensure_open_lottery_draw(db)
    db.execute("UPDATE lottery_draws SET pot = 5000.0 WHERE id = ?", (draw["id"],))
    # Jackpot ('472'), all 3 wrong order ('742', '247'), 2-match / 1 exact ('471')
    now = appmod.now_str()
    for code, who in (("472", bob), ("742", alice), ("247", alice), ("471", alice)):
        db.execute("INSERT INTO lottery_tickets (draw_id, user_id, code, price, status, created_at) "
                   "VALUES (?, ?, ?, 100, 'open', ?)", (draw["id"], who, code, now))
    db.commit()
    res = appmod.settle_due_lottery(db, force_draw_id=draw["id"], winning_code="472")
    assert res["jackpot_paid"] == pytest.approx(3000.0)                 # 60%
    assert res["other_paid"] == pytest.approx(1250.0 + 750.0)            # 25% split by two, 15% to one
    payouts = dict(db.execute("SELECT code, payout FROM lottery_tickets WHERE draw_id = ?", (draw["id"],)).fetchall())
    assert payouts["742"] == payouts["247"] == pytest.approx(625.0) and payouts["471"] == pytest.approx(750.0)
    assert res["next_pot"] == pytest.approx(0.0)
    db.close()

    # Admin early draw via POST /admin/lottery/draw
    login(env, "admin")
    tok = csrf(env.get("/lottery"))
    r2 = env.post("/admin/lottery/draw", data={"csrf_token": tok}, follow_redirects=True)
    assert r2.status_code == 200
    assert b"Draw complete!" in r2.data


def test_bulk_sell_selected_and_sell_all_lottery_tickets(env):
    alice = make_user("alice", 2000.0)
    db = appmod.connect()
    appmod.buy_lottery_tickets(db, alice, 5)
    tids = [r["id"] for r in db.execute("SELECT id FROM lottery_tickets WHERE user_id = ? ORDER BY id", (alice,)).fetchall()]
    db.close()

    login(env, "alice")
    tok = csrf(env.get("/lottery"))
    # Tickets cost 100, 103, 106, 109, 112 (Ⓜ530) and sell back for half that
    # Bulk sell the first 2 -> +Ⓜ101.50, 3 remain open
    r1 = env.post("/lottery/tickets/sell-bulk", data={"csrf_token": tok, "ticket_ids": [tids[0], tids[1]]},
                  follow_redirects=True)
    assert r1.status_code == 200
    assert b"Sold 2 lottery tickets" in r1.data
    db = appmod.connect()
    assert db.execute("SELECT balance FROM users WHERE id = ?", (alice,)).fetchone()[0] == pytest.approx(2000.0 - 530.0 + 101.5)
    assert db.execute("SELECT COUNT(*) FROM lottery_tickets WHERE user_id = ? AND status = 'open'", (alice,)).fetchone()[0] == 3
    db.close()

    # Sell all remaining 3 tickets -> +Ⓜ163.50, 0 remain open
    tok = csrf(env.get("/lottery"))
    r2 = env.post("/lottery/tickets/sell-bulk", data={"csrf_token": tok, "mode": "all"}, follow_redirects=True)
    assert r2.status_code == 200
    assert b"Sold 3 lottery tickets" in r2.data
    db = appmod.connect()
    assert db.execute("SELECT balance FROM users WHERE id = ?", (alice,)).fetchone()[0] == pytest.approx(2000.0 - 530.0 + 265.0)
    assert db.execute("SELECT COUNT(*) FROM lottery_tickets WHERE user_id = ? AND status = 'open'", (alice,)).fetchone()[0] == 0
    assert appmod.ensure_open_lottery_draw(db)["pot"] == pytest.approx(265.0)  # 530 in, 265 sold back
    db.close()


def test_weekly_lottery_jackpot_prediction_market_auto_creates_and_resolves(env):
    alice = make_user("alice", 5000.0)
    bob = make_user("bob", 5000.0)
    db = appmod.connect()
    draw1 = appmod.ensure_open_lottery_draw(db)
    mid1 = draw1["market_id"]
    assert mid1 is not None
    outs1 = appmod.get_outcomes(db, mid1)
    yes1, no1 = outs1[0]["id"], outs1[1]["id"]
    p0 = appmod.lmsr.prices([o["shares"] for o in outs1], appmod.market_b(2))
    assert p0[0] == pytest.approx(0.20, abs=1e-3)

    # Alice bets YES on the jackpot market, Bob buys 10 tickets
    appmod.execute_trade(db, alice, mid1, yes1, "buy", 100.0)
    codes_b = appmod.buy_lottery_tickets(db, bob, 10)
    db.close()

    # Neither the market page nor the lottery page shows players how many tickets are sold (that's the answer)
    page = env.get(f"/market/{mid1}")
    assert page.status_code == 200
    assert b"/ 336" not in page.data and b"Weekly Lottery" in page.data
    login(env, "bob")  # a regular player (alice signed up first, so she's the owner)
    lottery_page = env.get("/lottery").get_data(as_text=True)
    assert "tickets left" not in lottery_page and "Tickets sold" not in lottery_page
    admin = appmod.app.test_client()
    login(admin, "alice")
    assert "326</b> of 336 tickets left" in admin.get("/lottery").get_data(as_text=True)

    # Draw hits Bob's ticket -> market 1 auto-resolves YES, and draw 2 gets a brand-new open market!
    db = appmod.connect()
    alice_before = db.execute("SELECT balance FROM users WHERE id = ?", (alice,)).fetchone()[0]
    appmod.settle_due_lottery(db, force_draw_id=draw1["id"], winning_code=codes_b[0])
    m1 = db.execute("SELECT status, resolved_outcome_id FROM markets WHERE id = ?", (mid1,)).fetchone()
    assert m1["status"] == "resolved"
    assert m1["resolved_outcome_id"] == yes1
    alice_after = db.execute("SELECT balance FROM users WHERE id = ?", (alice,)).fetchone()[0]
    assert alice_after > alice_before

    draw2 = appmod.ensure_open_lottery_draw(db)
    assert draw2["market_id"] is not None and draw2["market_id"] != mid1
    db.close()


def test_the_jackpot_market_charges_an_entry_fee_into_the_pot(env):
    alice = make_user("alice", 1000.0)
    db = appmod.connect()
    draw = appmod.ensure_open_lottery_draw(db)
    yes = appmod.get_outcomes(db, draw["market_id"])[0]["id"]
    msg = appmod.execute_trade(db, alice, draw["market_id"], yes, "buy", 50.0)
    assert "entry fee to the weekly lottery pot" in msg
    assert appmod.ensure_open_lottery_draw(db)["pot"] == pytest.approx(10.0)
    appmod.execute_trade(db, alice, draw["market_id"], yes, "buy", 50.0)   # only the first bet pays it
    assert appmod.ensure_open_lottery_draw(db)["pot"] == pytest.approx(10.0)
    db.close()


def test_ticket_price_scales_with_the_pot_and_tickets_held():
    assert appmod.lottery_ticket_price(0.0, 0) == 100.0
    assert appmod.lottery_ticket_price(50000.0, 0) == 200.0       # 0.4% of the pot once that's over Ⓜ100
    assert appmod.lottery_ticket_price(50000.0, 10) == 260.0      # +3% per ticket already held
    # buying in one go costs the same as one at a time
    one_by_one, pot = [], 1000.0
    for held in range(20):
        p = appmod.lottery_ticket_price(pot, held)
        one_by_one.append(p)
        pot += p
    assert appmod.lottery_price_schedule(1000.0, 0, 20) == one_by_one


def test_income_tax_brackets_are_marginal():
    due = appmod.income_tax_due
    assert due(0) == 0 and due(-500) == 0 and due(1000) == 0
    assert due(2000) == 30.0                       # 3% of the 1,000 above Ⓜ1,000
    assert due(20000) == 270.0 + 600.0             # 3% of 9,000 + 6% of 10,000
    assert due(1_000_000) == 270.0 + 5400.0 + 90000.0
    assert due(2_000_000) == 270.0 + 5400.0 + 90000.0 + 150000.0  # 15% above Ⓜ1M
    # millionaires pay 10-15% overall
    assert 0.09 < due(1_000_000) / 1_000_000 < 0.10 and 0.12 < due(2_000_000) / 2_000_000 < 0.15
    assert due(100_000_000) / 100_000_000 < 0.15
    assert appmod.income_tax_rate(500) == 0.0 and appmod.income_tax_rate(5_000_000) == 0.15


def test_weekly_income_tax_funds_the_pot_and_the_bottom(env):
    rich = make_user("rich", 10000.0)
    poor = [make_user(f"poor{i}", 100.0 + i) for i in range(4)]
    mid = [make_user(f"mid{i}", 3000.0 + i) for i in range(4)]
    db = appmod.connect()
    for u in [rich] + poor + mid:  # everyone active lately
        appmod.log_activity(db, u, "bonus", 0, None, "test")
    db.commit()
    appmod.set_missing_tax_marks(db)            # the clock starts now: nobody owes anything yet
    assert db.execute("SELECT COUNT(*) FROM users WHERE tax_mark IS NULL").fetchone()[0] == 0

    # rich gains Ⓜ20,000 this week; an admin gift isn't income
    db.execute("UPDATE users SET balance = balance + 20000 WHERE id = ?", (rich,))
    db.execute("UPDATE users SET balance = balance + 5000 WHERE id = ?", (mid[0],))
    appmod.shift_tax_mark(db, mid[0], 5000.0)
    db.commit()
    assert appmod.taxable_gain(db, rich) == (20000.0, 870.0)
    total_before = db.execute("SELECT SUM(balance) FROM users").fetchone()[0]

    draw = appmod.ensure_open_lottery_draw(db)
    db.commit()
    res = appmod.collect_income_tax(db, draw["id"])
    assert res["collected"] == 870.0 and res["payers"] == 1
    bal = lambda u: db.execute("SELECT balance FROM users WHERE id = ?", (u,)).fetchone()[0]
    assert bal(rich) == 30000.0 - 870.0
    assert bal(mid[0]) == 8000.0                # the admin gift wasn't taxed
    # 20% to the poorest quarter of the 8 active non-payers (2 players), the rest into the pot
    assert bal(poor[0]) == 100.0 + 87.0 and bal(poor[1]) == 101.0 + 87.0
    assert bal(poor[2]) == 102.0 and bal(mid[1]) == 3001.0
    d = db.execute("SELECT pot, tax_inflows FROM lottery_draws WHERE id = ?", (draw["id"],)).fetchone()
    assert d["pot"] == d["tax_inflows"] == 870.0 * 0.8
    # nothing created or destroyed
    assert db.execute("SELECT SUM(balance) FROM users").fetchone()[0] + d["pot"] == pytest.approx(total_before)

    # only once per draw, and next week only new gains count (and rebates aren't taxed back)
    assert appmod.collect_income_tax(db, draw["id"]) is None
    assert appmod.taxable_gain(db, rich)[0] == 0.0
    assert appmod.taxable_gain(db, poor[0])[0] == 0.0
    # a losing week has to be won back before anything is taxed
    db.execute("UPDATE users SET balance = balance - 5000 WHERE id = ?", (rich,))
    db.commit()
    assert appmod.taxable_gain(db, rich)[0] == 0.0
    db.execute("UPDATE users SET balance = balance + 6000 WHERE id = ?", (rich,))
    db.commit()
    assert appmod.taxable_gain(db, rich)[0] == 1000.0
    db.close()


def test_income_tax_is_collected_with_the_draw_and_shown(env):
    rich = make_user("rich", 1000.0)
    db = appmod.connect()
    appmod.set_missing_tax_marks(db)
    db.execute("UPDATE users SET balance = balance + 11000 WHERE id = ?", (rich,))
    db.commit()
    draw = appmod.ensure_open_lottery_draw(db)
    db.commit()
    login(env, "rich")
    page = env.get("/lottery").get_data(as_text=True)
    assert "Income tax" in page and "Ⓜ11,000.00" in page and "Ⓜ330.00" in page  # 3% of 9,000 + 6% of 1,000
    assert "Income tax" in env.get("/how-it-works").get_data(as_text=True)
    res = appmod.settle_due_lottery(db, force_draw_id=draw["id"])
    assert res is not None
    assert db.execute("SELECT balance FROM users WHERE id = ?", (rich,)).fetchone()[0] == 12000.0 - 330.0
    assert db.execute("SELECT tax_inflows FROM lottery_draws WHERE id = ?", (draw["id"],)).fetchone()[0] == 330.0  # nobody else to rebate, so it all goes in
    db.close()


def test_players_worth_under_1000_get_half_price_tickets(env):
    poor = make_user("poor", 600.0)
    rich = make_user("rich", 5000.0)
    db = appmod.connect()
    assert appmod.lottery_price_rate(db, poor) == 0.5
    assert appmod.lottery_price_rate(db, rich) == 1.0
    appmod.buy_lottery_tickets(db, poor, 2)
    paid = [r[0] for r in db.execute("SELECT price FROM lottery_tickets WHERE user_id = ? ORDER BY id", (poor,))]
    assert paid == [50.0, 51.5]                  # half of 100 and of 103
    assert db.execute("SELECT balance FROM users WHERE id = ?", (poor,)).fetchone()[0] == pytest.approx(600 - 101.5)
    assert appmod.ensure_open_lottery_draw(db)["pot"] == pytest.approx(101.5)  # the pot gets what was paid
    appmod.buy_lottery_tickets(db, rich, 1)
    assert db.execute("SELECT price FROM lottery_tickets WHERE user_id = ?", (rich,)).fetchone()[0] == pytest.approx(
        appmod.lottery_ticket_price(101.5, 0))
    db.close()
    login(env, "poor")
    page = env.get("/lottery").get_data(as_text=True)
    assert "You get the discount" in page
