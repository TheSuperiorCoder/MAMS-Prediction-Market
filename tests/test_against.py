import math
import os
import re
import sys
import tempfile
from datetime import datetime, timedelta

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ["MAMS_DB"] = os.path.join(tempfile.mkdtemp(), "test_against.db")

import lmsr  # noqa: E402
import app as appmod  # noqa: E402


@pytest.fixture
def env(monkeypatch, tmp_path):
    old_db = appmod.DB_PATH
    appmod.DB_PATH = str(tmp_path / "against.db")
    monkeypatch.setattr(appmod, "OWNER_USERNAME", "")
    appmod.init_db()
    appmod.app.config["TESTING"] = True
    appmod.clear_rate_limits()
    try:
        yield appmod.app.test_client()
    finally:
        appmod.DB_PATH = old_db


def future(days=2):
    return (datetime.now() + timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")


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


def make_multi(labels=("Alpha", "Beta", "Gamma", "Delta"), creator=None):
    db = appmod.connect()
    mid = appmod.create_market(
        db, "Which option wins?", "Resolves to whichever option wins officially.", "Other",
        future(3), list(labels), appmod.market_b(len(labels)), creator,
    )
    outs = appmod.get_outcomes(db, mid)
    db.close()
    return mid, [o["id"] for o in outs]


def make_binary(creator=None):
    db = appmod.connect()
    mid = appmod.create_market(
        db, "Will it snow?", "Resolves YES if Mass Academy cancels school for snow.", "Weather",
        future(3), ["Yes", "No"], appmod.market_b(2), creator,
    )
    outs = appmod.get_outcomes(db, mid)
    db.close()
    return mid, [o["id"] for o in outs]


def login(client, name):
    tok = csrf(client.get("/login"))
    client.post("/login", data={"csrf_token": tok, "username": name, "password": "secret1"})


def test_buy_against_decreases_target_and_scales_others_proportionally(env):
    alice = make_user("alice", 1000.0)
    bob = make_user("bob", 1000.0)
    mid, oids = make_multi()
    db = appmod.connect()
    # First create unequal odds so proportionality is non-trivial.
    appmod.execute_trade(db, alice, mid, oids[1], "buy", 300.0, side="for")
    appmod.execute_trade(db, alice, mid, oids[2], "buy", 100.0, side="for")
    outs_before = appmod.get_outcomes(db, mid)
    p_before = lmsr.prices([o["shares"] for o in outs_before], appmod.market_b(4))

    # Bob bets AGAINST oids[0].
    appmod.execute_trade(db, bob, mid, oids[0], "buy", 200.0, side="against")
    outs_after = appmod.get_outcomes(db, mid)
    p_after = lmsr.prices([o["shares"] for o in outs_after], appmod.market_b(4))
    db.close()

    assert sum(p_after) == pytest.approx(1.0, abs=1e-9)
    assert p_after[0] < p_before[0]
    for k in (1, 2, 3):
        assert p_after[k] > p_before[k]
    # Exact proportionality among all other outcomes: p_after[j] / p_before[j] is identical for j != 0.
    ratios = [p_after[k] / p_before[k] for k in (1, 2, 3)]
    assert ratios[0] == pytest.approx(ratios[1], rel=1e-9)
    assert ratios[1] == pytest.approx(ratios[2], rel=1e-9)


def test_against_round_trip_never_mints_coins(env):
    alice = make_user("alice", 1000.0)
    mid, oids = make_multi()
    db = appmod.connect()
    for amt in (1.0, 7.37, 50.0, 250.0):
        bal_before = db.execute("SELECT balance FROM users WHERE id = ?", (alice,)).fetchone()[0]
        appmod.execute_trade(db, alice, mid, oids[0], "buy", amt, side="against")
        pos = db.execute("SELECT shares FROM positions WHERE user_id = ? AND outcome_id = ? AND side = 'against'",
                         (alice, oids[0])).fetchone()
        appmod.execute_trade(db, alice, mid, oids[0], "sell", pos["shares"], side="against")
        bal_after = db.execute("SELECT balance FROM users WHERE id = ?", (alice,)).fetchone()[0]
        assert bal_after <= bal_before
    db.close()


def test_against_rejected_on_binary_markets(env):
    alice = make_user("alice", 1000.0)
    mid, oids = make_binary()
    db = appmod.connect()
    with pytest.raises(appmod.TradeError, match="multiple-choice"):
        appmod.execute_trade(db, alice, mid, oids[0], "buy", 50.0, side="against")
    with pytest.raises(appmod.TradeError, match="multiple-choice"):
        appmod.place_limit_order(db, alice, mid, oids[0], "buy", 50.0, 0.6, side="against")
    db.close()


def test_buy_against_sells_for_first_partial_and_full_flip(env):
    alice = make_user("alice", 1000.0)
    mid, oids = make_multi()
    db = appmod.connect()

    # Alice buys Ⓜ100 FOR Alpha.
    appmod.execute_trade(db, alice, mid, oids[0], "buy", 100.0, side="for")
    pos_for_1 = db.execute("SELECT shares FROM positions WHERE user_id = ? AND outcome_id = ? AND side = 'for'",
                           (alice, oids[0])).fetchone()["shares"]
    bal_1 = db.execute("SELECT balance FROM users WHERE id = ?", (alice,)).fetchone()[0]

    # Partial unwind: Alice enters "Buy Against Alpha: Ⓜ30" -> sells ~Ⓜ30 of For shares, 0 Against opened.
    appmod.execute_trade(db, alice, mid, oids[0], "buy", 30.0, side="against")
    pos_for_2 = db.execute("SELECT shares FROM positions WHERE user_id = ? AND outcome_id = ? AND side = 'for'",
                           (alice, oids[0])).fetchone()["shares"]
    pos_ag_2 = db.execute("SELECT shares FROM positions WHERE user_id = ? AND outcome_id = ? AND side = 'against'",
                          (alice, oids[0])).fetchone()
    bal_2 = db.execute("SELECT balance FROM users WHERE id = ?", (alice,)).fetchone()[0]
    assert pos_for_2 < pos_for_1
    assert pos_ag_2 is None
    assert bal_2 > bal_1  # unwinding returned cash

    # Full flip: Alice enters "Buy Against Alpha: Ⓜ120" -> sells all remaining For shares (~Ⓜ70), then buys ~Ⓜ50 Against.
    appmod.execute_trade(db, alice, mid, oids[0], "buy", 120.0, side="against")
    pos_for_3 = db.execute("SELECT shares FROM positions WHERE user_id = ? AND outcome_id = ? AND side = 'for'",
                           (alice, oids[0])).fetchone()
    pos_ag_3 = db.execute("SELECT shares FROM positions WHERE user_id = ? AND outcome_id = ? AND side = 'against'",
                          (alice, oids[0])).fetchone()
    assert pos_for_3 is None
    assert pos_ag_3 is not None and pos_ag_3["shares"] > 0

    # Reverse direction: Alice enters "Buy For Alpha: Ⓜ100" -> sells all Against shares (~Ⓜ50), then buys ~Ⓜ50 For.
    appmod.execute_trade(db, alice, mid, oids[0], "buy", 100.0, side="for")
    pos_for_4 = db.execute("SELECT shares FROM positions WHERE user_id = ? AND outcome_id = ? AND side = 'for'",
                           (alice, oids[0])).fetchone()
    pos_ag_4 = db.execute("SELECT shares FROM positions WHERE user_id = ? AND outcome_id = ? AND side = 'against'",
                          (alice, oids[0])).fetchone()
    assert pos_ag_4 is None
    assert pos_for_4 is not None and pos_for_4["shares"] > 0
    db.close()


def test_against_resolution_payout_and_pot_bonus(env):
    alice = make_user("alice", 1000.0)
    bob = make_user("bob", 1000.0)
    mid, oids = make_multi()
    db = appmod.connect()

    # Alice bets FOR Alpha; Bob bets AGAINST Alpha.
    appmod.execute_trade(db, alice, mid, oids[0], "buy", 100.0, side="for")
    appmod.execute_trade(db, bob, mid, oids[0], "buy", 100.0, side="against")
    bob_shares = db.execute("SELECT shares FROM positions WHERE user_id = ? AND outcome_id = ? AND side = 'against'",
                            (bob, oids[0])).fetchone()["shares"]
    bob_bal_before = db.execute("SELECT balance FROM users WHERE id = ?", (bob,)).fetchone()[0]
    alice_bal_before = db.execute("SELECT balance FROM users WHERE id = ?", (alice,)).fetchone()[0]

    # Beta wins -> Bob's Against Alpha wins Ⓜ1/share + leftover pot; Alice's For Alpha loses.
    appmod.resolve_market(db, mid, oids[1])
    bob_bal_after = db.execute("SELECT balance FROM users WHERE id = ?", (bob,)).fetchone()[0]
    alice_bal_after = db.execute("SELECT balance FROM users WHERE id = ?", (alice,)).fetchone()[0]
    assert alice_bal_after == pytest.approx(alice_bal_before)
    assert bob_bal_after >= round(bob_bal_before + bob_shares, 2)
    db.close()


def test_against_resolution_loses_when_target_wins(env):
    bob = make_user("bob", 1000.0)
    mid, oids = make_multi()
    db = appmod.connect()
    appmod.execute_trade(db, bob, mid, oids[0], "buy", 100.0, side="against")
    bob_bal_before = db.execute("SELECT balance FROM users WHERE id = ?", (bob,)).fetchone()[0]
    appmod.resolve_market(db, mid, oids[0])
    bob_bal_after = db.execute("SELECT balance FROM users WHERE id = ?", (bob,)).fetchone()[0]
    assert bob_bal_after == pytest.approx(bob_bal_before)
    db.close()


def test_limit_order_against_buy_sell_and_unwind(env):
    alice = make_user("alice", 1000.0)
    bob = make_user("bob", 1000.0)
    mid, oids = make_multi()
    db = appmod.connect()

    # Initial price of Alpha is 25%, so Against Alpha is 75%.
    # Bob places a Buy Against Alpha limit at <= 70% (triggers when Alpha rises >= 30%).
    msg = appmod.place_limit_order(db, bob, mid, oids[0], "buy", 100.0, 0.70, side="against")
    assert "placed" in msg.lower()
    order = db.execute("SELECT * FROM limit_orders WHERE user_id = ?", (bob,)).fetchone()
    assert order["status"] == "open"
    assert order["side"] == "against"

    # Alice buys Alpha heavily, pushing Alpha above 30% (Against Alpha below 70%) -> Bob's limit fills!
    appmod.execute_trade(db, alice, mid, oids[0], "buy", 600.0, side="for")
    order_after = db.execute("SELECT * FROM limit_orders WHERE id = ?", (order["id"],)).fetchone()
    bob_pos = db.execute("SELECT shares FROM positions WHERE user_id = ? AND outcome_id = ? AND side = 'against'",
                         (bob, oids[0])).fetchone()
    assert bob_pos is not None and bob_pos["shares"] > 0
    assert order_after["remaining"] < 100.0

    # Now Bob places a Sell Against Alpha limit at >= 80%, then Alice sells Alpha -> Against Alpha rises -> fills!
    appmod.place_limit_order(db, bob, mid, oids[0], "sell", bob_pos["shares"], 0.76, side="against")
    alice_pos = db.execute("SELECT shares FROM positions WHERE user_id = ? AND outcome_id = ? AND side = 'for'",
                           (alice, oids[0])).fetchone()
    appmod.execute_trade(db, alice, mid, oids[0], "sell", alice_pos["shares"], side="for")
    # Also test limit order unwind: Alice buys For Alpha, then places an immediately marketable Buy Against Alpha limit.
    appmod.execute_trade(db, alice, mid, oids[0], "buy", 50.0, side="for")
    appmod.place_limit_order(db, alice, mid, oids[0], "buy", 80.0, 0.90, side="against")
    alice_for = db.execute("SELECT shares FROM positions WHERE user_id = ? AND outcome_id = ? AND side = 'for'",
                           (alice, oids[0])).fetchone()
    alice_ag = db.execute("SELECT shares FROM positions WHERE user_id = ? AND outcome_id = ? AND side = 'against'",
                          (alice, oids[0])).fetchone()
    assert alice_for is None
    assert alice_ag is not None and alice_ag["shares"] > 0
    db.close()


def test_quote_api_and_trade_route_for_against(env):
    alice = make_user("alice", 1000.0)
    mid, oids = make_multi()
    login(env, "alice")

    # Quote API for Against
    q_resp = env.get(f"/api/quote?market={mid}&outcome={oids[0]}&action=buy&side=against&value=50")
    data = q_resp.get_json()
    assert data["ok"] is True
    assert data["side"] == "against"
    assert data["shares"] > 50.0  # Against price ~75¢ -> >66 shares for Ⓜ50
    assert data["new_price"] > 0.75

    # Submit trade via POST route
    page = env.get(f"/market/{mid}")
    assert b"Against" in page.data
    tok = csrf(page)
    resp = env.post(f"/market/{mid}/trade", data={
        "csrf_token": tok, "outcome_id": oids[0], "action": "buy",
        "side": "against", "order_type": "market", "value": "50",
    }, follow_redirects=True)
    assert resp.status_code == 200
    assert b"Against Alpha" in resp.data

    # Portfolio renders Against position cleanly
    port = env.get("/portfolio")
    assert port.status_code == 200
    assert b"Against Alpha" in port.data


def test_admin_cancel_trade_and_loan_seizure_for_against(env):
    alice = make_user("alice", 1000.0)
    bob = make_user("bob", 1000.0)
    mid, oids = make_multi()
    db = appmod.connect()

    # Buy Against, then admin cancels that trade -> restores shares and balance.
    appmod.execute_trade(db, alice, mid, oids[0], "buy", 100.0, side="against")
    tid = db.execute("SELECT id FROM trades WHERE user_id = ? ORDER BY id DESC LIMIT 1", (alice,)).fetchone()[0]
    refund, _ = appmod.cancel_trade(db, tid)
    assert refund == pytest.approx(100.0)
    outs = appmod.get_outcomes(db, mid)
    assert all(abs(o["shares"]) < 1e-6 for o in outs)

    # Loan default seizure of an Against position
    lid = appmod.offer_loan(db, bob, "alice", 200.0, 0.0, 1)
    appmod.accept_loan(db, lid, alice)
    appmod.execute_trade(db, alice, mid, oids[0], "buy", 300.0, side="against")
    # Spend remaining cash so seizure is needed
    db.execute("UPDATE users SET balance = 0 WHERE id = ?", (alice,))
    past = (datetime.now() - timedelta(days=5)).strftime("%Y-%m-%d %H:%M:%S")
    db.execute("UPDATE loans SET due_at = ? WHERE id = ?", (past, lid))
    db.commit()

    loan = db.execute("SELECT * FROM loans WHERE id = ?", (lid,)).fetchone()
    cols = appmod.collectable_positions(db, loan, bob)
    assert len(cols) == 1
    assert cols[0]["side"] == "against"
    assert "Against" in cols[0]["label"]

    msg = appmod.seize_position(db, lid, bob, oids[0], "take", side="against")
    assert "Against Alpha" in msg
    bob_ag = db.execute("SELECT shares FROM positions WHERE user_id = ? AND outcome_id = ? AND side = 'against'",
                        (bob, oids[0])).fetchone()
    assert bob_ag is not None and bob_ag["shares"] > 0
    db.close()
