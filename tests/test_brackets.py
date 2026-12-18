import json
import os
import re
import sys
import tempfile
from datetime import datetime, timedelta

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ["MAMS_DB"] = os.path.join(tempfile.mkdtemp(), "test_brackets.db")

import app as appmod  # noqa: E402
import brackets  # noqa: E402


@pytest.fixture
def env(monkeypatch, tmp_path):
    old_db = appmod.DB_PATH
    appmod.DB_PATH = str(tmp_path / "brackets.db")
    monkeypatch.setattr(appmod, "OWNER_USERNAME", "")
    appmod.init_db()
    appmod.app.config["TESTING"] = True
    appmod.clear_rate_limits()
    try:
        yield appmod.app.test_client()
    finally:
        appmod.DB_PATH = old_db


def make_user(name, balance=1000.0, is_admin=0):
    db = appmod.connect()
    cur = db.execute(
        "INSERT INTO users (username, password_hash, balance, is_admin, created_at, email, email_verified) "
        "VALUES (?, ?, ?, ?, ?, ?, 1)",
        (name, appmod.generate_password_hash("secret1"), balance, is_admin, appmod.now_str(), f"{name}@example.com"))
    db.commit()
    db.close()
    return cur.lastrowid


def csrf(resp):
    return re.search(r'name="csrf_token" value="([0-9a-f]+)"', resp.get_data(as_text=True)).group(1)


def login(client, username):
    r = client.get("/login")
    return client.post("/login", data={"username": username, "password": "secret1", "csrf_token": csrf(r)},
                       follow_redirects=True)


def balance(db, uid):
    return db.execute("SELECT balance FROM users WHERE id = ?", (uid,)).fetchone()["balance"]


def new_bracket(db, admin, teams=("A", "B", "C", "D"), fee=0.0, reward=10.0, prizes=(300.0, 150.0, 75.0)):
    bid = appmod.create_bracket(db, admin, "Playoffs", "", list(teams), datetime.now() + timedelta(days=1),
                                fee, reward, prizes)
    db.commit()
    return bid


def lock(db, bid):
    db.execute("UPDATE brackets SET locks_at = ? WHERE id = ?",
               ((datetime.now() - timedelta(minutes=1)).strftime("%Y-%m-%d %H:%M:%S"), bid))
    db.commit()


# ---------------------------------------------------------------- pure logic

def test_seeding_byes_and_game_counts():
    assert brackets.seed_order(8) == [1, 8, 4, 5, 2, 7, 3, 6]
    for n in range(2, 65):
        games = brackets.build_games(n)
        assert len(brackets.playable(games)) == n - 1  # one game eliminates one team
        assert games[-1]["feed"] is not None or n == 2
    six = brackets.build_games(6)
    byes = sorted(g["bye"] for g in six if g["bye"] is not None)
    assert byes == [0, 1]  # seeds 1 and 2 skip the first round
    # with byes, seed 1's second-round game is already half known
    assert brackets.participants(six, 4, {})[0] == 0


def test_clean_picks_drops_impossible_and_dependent_picks():
    games = brackets.build_games(4)  # games 0: 1v4, 1: 2v3, 2: final
    assert brackets.clean_picks(games, {0: 0, 1: 1, 2: 1}) == {0: 0, 1: 1, 2: 1}
    assert brackets.clean_picks(games, {0: 1, 1: 1, 2: 1}) == {1: 1, 2: 1}  # seed 2 isn't in game 0
    assert brackets.clean_picks(games, {0: 0, 1: 2, 2: 1}) == {0: 0, 1: 2}  # final pick relied on seed 2 winning
    correct, points = brackets.score(games, {0: 0, 1: 1, 2: 0}, {0: 0, 1: 2, 2: 0})
    assert (correct, points) == (2, 1 + 2)


# ---------------------------------------------------------------- money and flow

def test_full_bracket_pays_per_pick_and_top_three(env):
    admin = make_user("boss", is_admin=1)
    alice, bob, carol, dan = (make_user(n) for n in ("alice", "bob", "carol", "dan"))
    db = appmod.connect()
    bid = new_bracket(db, admin, fee=5.0)
    pot0 = db.execute("SELECT pot FROM lottery_draws WHERE status = 'open'").fetchone()
    pot0 = pot0["pot"] if pot0 else 0.0
    appmod.save_bracket_picks(db, alice, bid, {0: 0, 1: 1, 2: 0})   # all right
    appmod.save_bracket_picks(db, bob, bid, {0: 0, 1: 2, 2: 0})     # misses game 1
    appmod.save_bracket_picks(db, carol, bid, {0: 3, 1: 1, 2: 1})   # misses game 0 and the final
    appmod.save_bracket_picks(db, dan, bid, {0: 3})                 # partial bracket
    appmod.save_bracket_picks(db, alice, bid, {0: 0, 1: 1, 2: 0})   # editing again isn't charged twice
    assert balance(db, alice) == 995.0
    assert db.execute("SELECT pot FROM lottery_draws WHERE status = 'open'").fetchone()["pot"] == pot0 + 20.0
    lock(db, bid)
    with pytest.raises(appmod.TradeError, match="locked"):
        appmod.save_bracket_picks(db, alice, bid, {0: 3})

    assert appmod.set_bracket_result(db, bid, 0, 0) == (2, False)  # alice and bob
    assert appmod.set_bracket_result(db, bid, 1, 1) == (2, False)  # alice and carol
    with pytest.raises(appmod.TradeError):
        appmod.set_bracket_result(db, bid, 2, 2)  # seed 3 isn't in the final
    assert appmod.set_bracket_result(db, bid, 2, 0) == (2, True)   # alice and bob

    assert balance(db, alice) == 995.0 + 30.0 + 300.0
    assert balance(db, bob) == 995.0 + 20.0 + 150.0
    assert balance(db, carol) == 995.0 + 10.0 + 75.0
    assert balance(db, dan) == 995.0
    br = db.execute("SELECT * FROM brackets WHERE id = ?", (bid,)).fetchone()
    assert br["status"] == "finished"
    places = {r["user_id"]: (r["place"], r["correct"]) for r in db.execute("SELECT * FROM bracket_entries")}
    assert places[alice] == (1, 3) and places[bob] == (2, 2) and places[carol] == (3, 1) and places[dan] == (None, 0)
    with pytest.raises(appmod.TradeError):
        appmod.set_bracket_result(db, bid, 2, 1)
    kinds = {r[0] for r in db.execute("SELECT kind FROM activity WHERE user_id = ?", (alice,))}
    assert "bracket" in kinds
    db.close()


def test_ranking_most_correct_then_earlier_entry(env):
    admin = make_user("boss", is_admin=1)
    early, late, pointy = make_user("early"), make_user("late"), make_user("pointy")
    db = appmod.connect()
    bid = new_bracket(db, admin, reward=0.0, prizes=(100.0, 50.0, 0.0))
    appmod.save_bracket_picks(db, early, bid, {0: 0, 1: 2, 2: 3})   # final pick impossible, dropped; 1 correct
    appmod.save_bracket_picks(db, late, bid, {0: 0, 1: 2, 2: 3})    # same, entered later
    appmod.save_bracket_picks(db, pointy, bid, {0: 3, 1: 1, 2: 1})  # game 1 and the final right
    lock(db, bid)
    appmod.set_bracket_result(db, bid, 0, 0)
    appmod.set_bracket_result(db, bid, 1, 1)
    appmod.set_bracket_result(db, bid, 2, 1)
    order = [r["username"] for r in appmod.bracket_standings(db, bid)]
    assert order == ["pointy", "early", "late"]
    assert balance(db, pointy) == 1100.0 and balance(db, early) == 1050.0 and balance(db, late) == 1000.0
    db.close()


def test_undo_takes_back_rewards_and_cancel_refunds_fees(env, monkeypatch):
    # a game whose market has paid out can't be undone, so test the undo itself on games without markets
    monkeypatch.setattr(appmod, "ensure_bracket_markets", lambda db, bid: 0)
    admin = make_user("boss", is_admin=1)
    alice = make_user("alice")
    db = appmod.connect()
    bid = new_bracket(db, admin, fee=20.0, reward=10.0)
    appmod.save_bracket_picks(db, alice, bid, {0: 0, 1: 1, 2: 0})
    lock(db, bid)
    appmod.set_bracket_result(db, bid, 0, 0)
    appmod.set_bracket_result(db, bid, 1, 1)
    assert balance(db, alice) == 1000.0
    with pytest.raises(appmod.TradeError):
        appmod.set_bracket_result(db, bid, 0, 3)  # already has a result
    appmod.undo_bracket_result(db, bid, 1)
    assert balance(db, alice) == 990.0
    assert db.execute("SELECT correct, earned FROM bracket_entries").fetchone()[:] == (1, 10.0)
    appmod.set_bracket_result(db, bid, 1, 2)   # the corrected result: alice had it wrong
    assert balance(db, alice) == 990.0
    appmod.cancel_bracket(db, bid)
    assert balance(db, alice) == 1010.0  # fee back, the reward she earned is kept
    with pytest.raises(appmod.TradeError):
        appmod.set_bracket_result(db, bid, 2, 0)
    db.close()


def test_undo_only_the_latest_result_in_a_path(env, monkeypatch):
    # a game whose market has paid out can't be undone, so test the undo itself on games without markets
    monkeypatch.setattr(appmod, "ensure_bracket_markets", lambda db, bid: 0)
    admin = make_user("boss", is_admin=1)
    db = appmod.connect()
    bid = new_bracket(db, admin, teams="ABCDEFGH")  # games 0-3, then 4 (0 v 1), 5 (2 v 3), final 6
    lock(db, bid)
    appmod.set_bracket_result(db, bid, 0, 0)
    appmod.set_bracket_result(db, bid, 1, 3)
    appmod.set_bracket_result(db, bid, 4, 0)
    with pytest.raises(appmod.TradeError, match="later game"):
        appmod.undo_bracket_result(db, bid, 0)
    appmod.undo_bracket_result(db, bid, 4)
    appmod.undo_bracket_result(db, bid, 0)
    assert appmod.bracket_results(db.execute("SELECT * FROM brackets").fetchone()) == {1: 3}
    db.close()


def test_entry_needs_the_fee_and_no_trade_ban(env):
    admin = make_user("boss", is_admin=1)
    poor, banned = make_user("poor", balance=3.0), make_user("banned")
    db = appmod.connect()
    bid = new_bracket(db, admin, fee=5.0)
    with pytest.raises(appmod.TradeError, match="entry fee"):
        appmod.save_bracket_picks(db, poor, bid, {0: 0})
    db.execute("INSERT INTO trade_bans (user_id, created_at) VALUES (?, ?)", (banned, appmod.now_str()))
    db.commit()
    with pytest.raises(appmod.TradeError, match="turned off"):
        appmod.save_bracket_picks(db, banned, bid, {0: 0})
    with pytest.raises(appmod.TradeError, match="at least one"):
        appmod.save_bracket_picks(db, admin, bid, {0: 2})  # impossible pick is dropped, leaving nothing
    db.close()


def test_create_validation(env):
    admin = make_user("boss", is_admin=1)
    db = appmod.connect()
    soon = datetime.now() + timedelta(days=1)
    for teams, when, prizes, msg in [
        (["A"], soon, (0, 0, 0), "between 2 and 64"),
        (["A", "a"], soon, (0, 0, 0), "only be listed once"),
        (["A", "B"], datetime.now() - timedelta(hours=1), (0, 0, 0), "future"),
        (["A", "B"], soon, (10, 20, 5), "1st ≥ 2nd"),
    ]:
        with pytest.raises(appmod.TradeError, match=msg):
            appmod.create_bracket(db, admin, "Title", "", teams, when, 0, 0, prizes)
    db.close()


# ---------------------------------------------------------------- pages and permissions

def test_pages_permissions_and_hidden_picks(env):
    admin = make_user("boss", is_admin=1)
    make_user("alice")
    make_user("bob")
    login(env, "boss")
    page = env.get("/brackets")
    assert page.status_code == 200 and 'id="new"' in page.get_data(as_text=True)
    r = env.post("/brackets", data={
        "csrf_token": csrf(page), "title": "Fantasy Playoffs", "description": "Week 15-17",
        "teams": "Kaushik\nLucca\nPranav\nAva\nBen\nCal", "locks_at": (datetime.now() + timedelta(days=2)).strftime("%Y-%m-%dT%H:%M"),
        "entry_fee": "0", "pick_reward": "10", "prize1": "300", "prize2": "150", "prize3": "75"}, follow_redirects=True)
    body = r.get_data(as_text=True)
    assert r.status_code == 200 and "Fantasy Playoffs" in body and "bye" in body
    db = appmod.connect()
    bid = db.execute("SELECT id FROM brackets").fetchone()["id"]
    db.close()
    assert "Brackets</a>" in env.get("/").get_data(as_text=True)  # in the nav while one is running

    env.get("/logout")
    login(env, "alice")
    page = env.get(f"/brackets/{bid}")
    assert page.status_code == 200 and "data-bracket-form" in page.get_data(as_text=True)
    assert env.post("/brackets", data={"csrf_token": csrf(page), "title": "x"}).status_code == 403
    assert env.post(f"/brackets/{bid}/result", data={"csrf_token": csrf(page), "game": "2", "team": "2"}).status_code == 403
    # 6 teams: games 0 and 2 are byes for seeds 1 and 2; game 1 is seed 4 v 5, game 3 seed 3 v 6
    r = env.post(f"/brackets/{bid}/picks", data={"csrf_token": csrf(page), "g1": "3", "g3": "2", "g4": "0", "g5": "1",
                                                 "g6": "0"}, follow_redirects=True)
    assert "5 of 5 games picked" in r.get_data(as_text=True)
    db = appmod.connect()
    alice_entry = db.execute("SELECT id FROM bracket_entries").fetchone()["id"]
    db.close()

    env.get("/logout")
    login(env, "bob")
    peek = env.get(f"/brackets/{bid}?entry={alice_entry}").get_data(as_text=True)
    assert "alice's picks" not in peek  # nobody sees picks before the lock
    db = appmod.connect()
    lock(db, bid)
    db.close()
    peek = env.get(f"/brackets/{bid}?entry={alice_entry}").get_data(as_text=True)
    assert "alice's picks" in peek and "data-bracket-form" not in peek

    env.get("/logout")
    login(env, "boss")
    admin_page = env.get(f"/brackets/{bid}")
    assert ">Won</button>" in admin_page.get_data(as_text=True)
    r = env.post(f"/brackets/{bid}/result", data={"csrf_token": csrf(admin_page), "game": "1", "team": "3"},
                 follow_redirects=True)
    assert "1 bracket picked it" in r.get_data(as_text=True)
    env.get("/logout")
    login(env, "alice")
    mine = env.get("/activity/mine").get_data(as_text=True)
    assert "kind-bracket" in mine and "picked Ava correctly" in mine  # (Ava is seed 4)
    assert env.get("/u/alice").status_code == 200
    env.get("/logout")
    assert env.get(f"/brackets/{bid}").status_code == 200 and env.get("/brackets").status_code == 200


def test_deleting_an_account_with_a_bracket(env):
    admin = make_user("boss", is_admin=1)
    alice = make_user("alice")
    db = appmod.connect()
    bid = new_bracket(db, admin)
    appmod.save_bracket_picks(db, alice, bid, {0: 0})
    appmod.delete_account(db, alice)
    appmod.delete_account(db, admin)
    assert db.execute("SELECT COUNT(*) FROM bracket_entries").fetchone()[0] == 0
    assert db.execute("SELECT created_by FROM brackets").fetchone()[0] is None
    db.close()


def test_markets_page_features_the_running_bracket(env):
    admin = make_user("boss", is_admin=1)
    alice = make_user("alice")
    assert "bracket-feature" not in env.get("/").get_data(as_text=True)
    db = appmod.connect()
    bid = new_bracket(db, admin)
    db.close()
    home = env.get("/").get_data(as_text=True)
    assert "bracket-feature" in home and "Playoffs" in home and "Fill out your bracket" in home
    login(env, "alice")
    db = appmod.connect()
    appmod.save_bracket_picks(db, alice, bid, {0: 0, 1: 1, 2: 0})
    lock(db, bid)
    appmod.set_bracket_result(db, bid, 0, 0)
    db.close()
    home = env.get("/").get_data(as_text=True)
    assert "You're in" in home and "1 right" in home and "leader: <b>alice</b>" in home
    db = appmod.connect()
    appmod.cancel_bracket(db, bid)
    db.close()
    assert "bracket-feature" not in env.get("/").get_data(as_text=True)


# ---------------------------------------------------------------- odds, analytics and match markets

def test_seed_odds_and_championship_chances_add_up():
    assert brackets.seed_prob(0, 7) == pytest.approx(8 ** 0.5 / (1 + 8 ** 0.5))  # about 74%
    assert brackets.seed_prob(7, 0) == pytest.approx(1 - brackets.seed_prob(0, 7))
    assert brackets.seed_prob(0, 3) == pytest.approx(2 / 3)
    for n in (2, 5, 8, 13):
        games = brackets.build_games(n)
        odds = brackets.advance_odds(games, {})
        champ = odds[brackets.final_id(games)]
        assert sum(champ.values()) == pytest.approx(1.0)
        assert max(champ, key=champ.get) == 0  # the top seed is the favorite
    # a result is certain: the loser can't win anything after it
    games = brackets.build_games(4)
    odds = brackets.advance_odds(games, {0: 3})  # seed 4 upsets seed 1
    assert odds[brackets.final_id(games)].get(0, 0.0) == 0.0
    assert brackets.eliminated(games, {0: 3}) == {0}
    assert brackets.max_correct(games, {0: 0, 1: 1, 2: 0}, {0: 3}) == 1  # only the other semifinal is still live


def test_entry_odds_simulation():
    import random
    games = brackets.build_games(4)
    results = {0: 0, 1: 1}  # semifinals done: 1 plays 2 in the final
    entries = [{"picks": {0: 0, 1: 1, 2: 0}}, {"picks": {0: 0, 1: 1, 2: 1}}, {"picks": {0: 3, 1: 2, 2: 3}}]
    odds = brackets.entry_odds(games, results, entries, random.Random(5), 2000)
    assert odds[2]["first"] == 0.0 and odds[2]["top3"] == 1.0
    assert odds[0]["first"] == pytest.approx(brackets.seed_prob(0, 1), abs=0.04)  # seed 1 beats seed 2 59% of the time
    assert odds[0]["first"] + odds[1]["first"] == pytest.approx(1.0)


def test_every_known_matchup_gets_a_market_that_follows_the_results(env):
    admin = make_user("admin", is_admin=1)
    bettor = make_user("bettor", 5000.0)
    db = appmod.connect()
    bid = new_bracket(db, admin)  # A B C D: semis A-D and B-C
    assert appmod.ensure_bracket_markets(db, bid) == 2
    assert appmod.ensure_bracket_markets(db, bid) == 0
    mk = appmod.bracket_markets(db, bid)
    assert set(mk) == {0, 1}
    m0 = mk[0]
    assert m0["status"] == "open" and m0["created_by"] is None and m0["category"] == "Sports"
    assert "A vs D" in m0["question"]
    outs = appmod.get_outcomes(db, m0["id"])
    assert [o["label"] for o in outs] == ["A", "D"]
    p = appmod.lmsr.prices([o["shares"] for o in outs], m0["b"])[0]
    assert p == pytest.approx(brackets.seed_prob(0, 3), abs=0.001)  # no picks yet: opens at the seed odds
    a_out, d_out = outs[0]["id"], outs[1]["id"]
    appmod.execute_trade(db, bettor, m0["id"], d_out, "buy", 300.0)
    lock(db, bid)

    # result in: the market pays out at once (no challenge window); the final's market opens once both are known
    before = balance(db, bettor)
    appmod.set_bracket_result(db, bid, 0, 3, admin)  # D upsets A
    m0 = db.execute("SELECT * FROM markets WHERE id = ?", (m0["id"],)).fetchone()
    assert m0["status"] == "resolved" and m0["resolved_outcome_id"] == d_out and m0["proposed_outcome_id"] is None
    assert balance(db, bettor) > before + 300.0
    with pytest.raises(appmod.TradeError, match="paid out"):
        appmod.undo_bracket_result(db, bid, 0)
    assert 2 not in appmod.bracket_markets(db, bid)
    appmod.set_bracket_result(db, bid, 1, 1, admin)
    final = appmod.bracket_markets(db, bid)[2]
    assert [o["label"] for o in appmod.get_outcomes(db, final["id"])] == ["D", "B"]

    # cancelling the bracket voids every market that hasn't paid out
    appmod.cancel_bracket(db, bid)
    statuses = {m["bracket_game"]: m["status"] for m in
                db.execute("SELECT * FROM markets WHERE bracket_id = ? ORDER BY id", (bid,)).fetchall()}
    assert statuses[0] == statuses[1] == "resolved" and statuses[2] == "cancelled"
    assert db.execute("SELECT COUNT(*) FROM markets WHERE bracket_id = ? AND status = 'open'", (bid,)).fetchone()[0] == 0
    db.close()


def test_undo_voids_the_next_games_market(env, monkeypatch):
    admin = make_user("admin", is_admin=1)
    db = appmod.connect()
    bid = new_bracket(db, admin)
    lock(db, bid)
    real_ensure = appmod.ensure_bracket_markets
    monkeypatch.setattr(appmod, "ensure_bracket_markets", lambda db, b: 0)  # the semifinals get no markets
    appmod.set_bracket_result(db, bid, 0, 0, admin)
    appmod.set_bracket_result(db, bid, 1, 1, admin)
    assert real_ensure(db, bid) == 1          # just the final's
    final = appmod.bracket_markets(db, bid)[2]
    monkeypatch.setattr(appmod, "ensure_bracket_markets", real_ensure)
    appmod.undo_bracket_result(db, bid, 1)    # its matchup is gone: voided and refunded
    assert db.execute("SELECT status FROM markets WHERE id = ?", (final["id"],)).fetchone()[0] == "cancelled"
    assert 2 not in appmod.bracket_markets(db, bid)
    db.close()


def test_win_chances_blend_seeds_with_picks():
    counts = brackets.pick_counts([{0: 3}, {0: 3}, {0: 3}, {0: 0}])
    assert counts == {0: {3: 3, 0: 1}}
    assert brackets.pick_prob({}, 0, 0, 3) == pytest.approx(brackets.seed_prob(0, 3))   # no picks: the seeds
    w = brackets.SEED_WEIGHT
    assert brackets.pick_prob(counts, 0, 0, 3) == pytest.approx((w * 2 / 3 + 1) / (w + 4))
    assert brackets.pick_prob(counts, 0, 3, 0) == pytest.approx(1 - brackets.pick_prob(counts, 0, 0, 3))
    many = brackets.pick_counts([{0: 3}] * 40)   # lots of brackets backing the underdog make it the favorite
    assert brackets.pick_prob(many, 0, 3, 0) > 0.5


def test_bracket_page_shows_status_odds_and_analytics(env):
    admin = make_user("admin", is_admin=1)
    alice = make_user("alice")
    bob = make_user("bob")
    db = appmod.connect()
    bid = new_bracket(db, admin, teams=("Lions", "Tigers", "Bears", "Wolves"))
    appmod.save_bracket_picks(db, alice, bid, {0: 0, 1: 1, 2: 0})
    appmod.save_bracket_picks(db, bob, bid, {0: 3, 1: 2, 2: 3})
    db.close()

    login(env, "alice")
    page = env.get(f"/brackets/{bid}").get_data(as_text=True)
    assert "Open for picks" in page and "Most likely to win" in page and "Up next" in page
    assert "Bet on this game" in page          # markets opened on their own (housekeeping)
    # Lions (seed 1) vs Wolves (seed 4): 2/3 from the seeds, one bracket each way -> (10 * 2/3 + 1) / 12 = 64%
    assert ">64%<" in page
    db = appmod.connect()
    lock(db, bid)
    appmod.set_bracket_result(db, bid, 0, 0, admin)  # Lions beat Wolves: bob's champion is out
    db.close()
    page = env.get(f"/brackets/{bid}").get_data(as_text=True)
    assert "Semifinals" in page and "1 / 3" in page and "3 / 4" in page
    assert "<s>Wolves</s>" in page and "Win" in page and "Top 3" in page
    an_db = appmod.connect()
    br = an_db.execute("SELECT * FROM brackets WHERE id = ?", (bid,)).fetchone()
    an = appmod.bracket_analytics(an_db, br, appmod.bracket_standings(an_db, bid))
    assert an["favorite"]["name"] == "Lions"
    entries = {e["username"]: an["entry"][e["id"]] for e in appmod.bracket_standings(an_db, bid)}
    assert entries["bob"]["max"] == 1 and entries["bob"]["first"] < entries["alice"]["first"]
    assert entries["alice"]["first"] + entries["bob"]["first"] == pytest.approx(1.0)
    an_db.close()
    # the Markets page card shows the stage and favorite
    home = env.get("/").get_data(as_text=True)
    assert "favorite: <b>Lions</b>" in home


def test_match_markets_start_at_the_bracket_odds_until_someone_bets(env):
    admin = make_user("admin", is_admin=1)
    pickers = [make_user(f"p{i}") for i in range(6)]
    bettor = make_user("bettor", 5000.0)
    db = appmod.connect()
    bid = new_bracket(db, admin)  # semis A-D (game 0) and B-C (game 1)
    appmod.ensure_bracket_markets(db, bid)
    for u in pickers:  # everyone backs the underdog D
        appmod.save_bracket_picks(db, u, bid, {0: 3})
    appmod.sync_bracket_market_prices(db, bid)
    br = db.execute("SELECT * FROM brackets WHERE id = ?", (bid,)).fetchone()
    shown = appmod.bracket_analytics(db, br, [])["games"][0]["pa"]
    assert shown == pytest.approx((10 * 2 / 3 + 0) / 16)  # seeds worth 10 picks, 6 picks for D
    mk = appmod.bracket_markets(db, bid)[0]
    outs = appmod.get_outcomes(db, mk["id"])
    price = appmod.lmsr.prices([o["shares"] for o in outs], mk["b"])[0]
    assert price == pytest.approx(shown, abs=0.002)  # the market sits at the shown chance
    # after a bet, the market's own price is left alone
    appmod.execute_trade(db, bettor, mk["id"], outs[0]["id"], "buy", 200.0)
    after_bet = [o["shares"] for o in appmod.get_outcomes(db, mk["id"])]
    appmod.save_bracket_picks(db, bettor, bid, {0: 3})
    appmod.sync_bracket_market_prices(db, bid)
    assert [o["shares"] for o in appmod.get_outcomes(db, mk["id"])] == after_bet
    db.close()


def test_analytics_sit_right_under_the_bracket_and_status(env):
    admin = make_user("admin", is_admin=1)
    alice = make_user("alice")
    db = appmod.connect()
    bid = new_bracket(db, admin, teams=("Lions", "Tigers", "Bears", "Wolves"))
    appmod.save_bracket_picks(db, alice, bid, {0: 0, 1: 1, 2: 0})
    db.close()
    login(env, "alice")
    page = env.get(f"/brackets/{bid}").get_data(as_text=True)
    status, champs, bracket = (page.index("bracket-status"), page.index("Most likely to win"),
                               page.index('class="bracket-scroll"'))
    assert bracket < status < champs              # the bracket first, then status and analytics
    assert champs < page.index('class="bk-leader')


def test_every_matchup_shows_odds_and_every_bracket_links_to_analytics(env):
    admin = make_user("admin", is_admin=1)
    alice = make_user("alice")
    db = appmod.connect()
    bid = new_bracket(db, admin, teams=("Lions", "Tigers", "Bears", "Wolves"))
    done = new_bracket(db, admin, teams=("X", "Y"))
    appmod.save_bracket_picks(db, alice, bid, {0: 0, 1: 1, 2: 0})
    db.close()
    login(env, "alice")
    page = env.get(f"/brackets/{bid}").get_data(as_text=True)
    # 2 semifinals + the final: every team slot carries a chance, including the final's (not known yet)
    assert page.count('class="bk-pct') >= 6
    assert f"/brackets/{bid}/analytics" in page and "Full analytics" in page
    lst = env.get("/brackets").get_data(as_text=True)
    assert f"/brackets/{bid}/analytics" in lst and f"/brackets/{done}/analytics" in lst
    a = env.get(f"/brackets/{bid}/analytics")
    assert a.status_code == 200
    text = a.get_data(as_text=True)
    for h in ("Championship odds", "Champion picks", "Every matchup", "round by round", "Standings"):
        assert h in text
    assert "Projected" in text      # the final, before its teams are known
    # a finished bracket still has analytics
    db = appmod.connect()
    lock(db, done)
    appmod.set_bracket_result(db, done, 0, 1, admin)
    db.close()
    t2 = env.get(f"/brackets/{done}/analytics").get_data(as_text=True)
    assert "Finished" in t2 and "🏆 Y" in t2
    assert env.get("/brackets/9999/analytics").status_code == 404


def test_bracket_comes_first_with_projected_advancement(env):
    admin = make_user("admin", is_admin=1)
    alice = make_user("alice")
    make_user("viewer")
    db = appmod.connect()
    bid = new_bracket(db, admin, teams=("Lions", "Tigers", "Bears", "Wolves"))
    appmod.save_bracket_picks(db, alice, bid, {0: 3, 1: 2, 2: 3})  # alice backs the underdogs
    lock(db, bid)
    db.close()
    login(env, "viewer")
    page = env.get(f"/brackets/{bid}").get_data(as_text=True)
    # order: current bracket with projections, then analytics, then picks
    top = page.index("Current bracket &amp; projections")
    assert top < page.index("bracket-status") < page.index("Most likely to win") < page.index('id="standings"') < page.index('id="picks"')
    assert "You didn't fill in this bracket" in page
    db = appmod.connect()
    br = db.execute("SELECT * FROM brackets WHERE id = ?", (bid,)).fetchone()
    an = appmod.bracket_analytics(db, br, appmod.bracket_standings(db, bid))
    db.close()
    rounds = an["projected"]
    semis, final = rounds[0]["games"], rounds[1]["games"][0]
    # the final is projected between the two projected semifinal winners, and its projected winner is one of them
    assert [s_["team"] for s_ in final["slots"]] == [semis[0]["winner"], semis[1]["winner"]]
    assert all(s_["projected"] for s_ in final["slots"])
    assert final["winner"] in (semis[0]["winner"], semis[1]["winner"])
    assert final["slots"][0]["p"] + final["slots"][1]["p"] == pytest.approx(1.0)
    assert an["projected_champion"] == ["Lions", "Tigers", "Bears", "Wolves"][final["winner"]]
    # once a semifinal is in, its winner is real in the final and only the other slot is projected
    db = appmod.connect()
    appmod.set_bracket_result(db, bid, 0, 3, admin)  # Wolves upset Lions
    db.close()
    page = env.get(f"/brackets/{bid}").get_data(as_text=True)
    top_bracket = page[page.index("Current bracket &amp; projections"):page.index("bracket-status")]
    fin = top_bracket[top_bracket.index('data-game="2"'):]
    assert "Wolves" in fin and fin.count('class="bk-name bk-proj"') == 1
    # viewing alice's picks puts them in the picks section at the bottom
    page = env.get(f"/brackets/{bid}?entry=1").get_data(as_text=True)
    assert page.index("alice's picks") > page.index('id="standings"')
