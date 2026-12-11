import os
import re
import sys
import tempfile
from datetime import datetime, timedelta

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ["MAMS_DB"] = os.path.join(tempfile.mkdtemp(), "test_profile_custom.db")

import app as appmod  # noqa: E402


@pytest.fixture
def env(monkeypatch, tmp_path):
    old_db = appmod.DB_PATH
    appmod.DB_PATH = str(tmp_path / "profile_custom.db")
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


def make_user(name, balance=1000.0):
    db = appmod.connect()
    cur = db.execute(
        "INSERT INTO users (username, password_hash, balance, is_admin, created_at, email, email_verified) "
        "VALUES (?, ?, ?, 0, ?, ?, 1)",
        (name, appmod.generate_password_hash("secret1"), balance, appmod.now_str(), f"{name}@example.com"),
    )
    db.commit()
    uid = cur.lastrowid
    db.close()
    return uid


def login(client, username):
    r = client.get("/login")
    return client.post("/login", data={"username": username, "password": "secret1", "csrf_token": csrf(r)},
                       follow_redirects=True)


def test_even_grids_no_overlap_and_no_default_titles_or_extra_default_pfps():
    assert len(appmod.PROFILE_TITLES) == 16
    assert len(appmod.PROFILE_AVATARS) == 16
    assert len(appmod.PROFILE_NAME_COLORS) == 8
    # Zero default titles; only Initial ("") is default for avatars and Default ("") for name colors
    assert all(ach is not None for _, _, _, _, ach in appmod.PROFILE_TITLES)
    assert [k for k, _, _, ach in appmod.PROFILE_AVATARS if ach is None] == [""]
    assert [k for k, _, _, _, ach in appmod.PROFILE_NAME_COLORS if ach is None] == [""]
    title_achs = {ach for _, _, _, _, ach in appmod.PROFILE_TITLES}
    avatar_achs = {ach for _, _, _, ach in appmod.PROFILE_AVATARS if ach is not None}
    nc_achs = {ach for _, _, _, _, ach in appmod.PROFILE_NAME_COLORS if ach is not None}
    assert title_achs.isdisjoint(avatar_achs)
    assert title_achs.isdisjoint(nc_achs)
    assert avatar_achs.isdisjoint(nc_achs)


def test_harder_achievements_degenerate_name_colors_and_public_profile(env):
    uid = make_user("alice", balance=1000.0)
    login(env, "alice")

    rp = env.get("/profile")
    assert rp.status_code == 200
    tok = csrf(rp)

    # Cannot equip locked Degenerate title, av_owl avatar, or nc_invisible name color
    r_locked = env.post("/account/customize", data={
        "csrf_token": tok, "profile_title": "degenerate", "profile_avatar": "av_owl", "profile_name_color": "nc_invisible",
    }, follow_redirects=True)
    assert "unlocked" in r_locked.get_data(as_text=True)

    # Unlock Degenerate (100 casino games, Ⓜ1,500 net loss), Quant (5 market losses), 500k net worth (Invisible + all NW avatars)
    db = appmod.connect()
    now = appmod.now_str()
    for mid_i in range(101, 106):
        db.execute("INSERT INTO activity (user_id, kind, amount, balance_after, market_id, detail, created_at) "
                   "VALUES (?, 'loss', 0, 15.0, ?, 'Lost', ?)", (uid, mid_i, now))  # also unlocks 'broke' (<25)
    for _ in range(100):
        db.execute("INSERT INTO casino_games (user_id, game, bet, payout, status, result, state, created_at, finished_at) "
                   "VALUES (?, 'slots', 55, 40, 'done', 'lose', '{}', ?, ?)", (uid, now, now))  # wager=5500, net_loss=1500
    db.execute("UPDATE users SET balance = 500000 WHERE id = ?", (uid,))
    db.commit()

    got = appmod.unlocked_achievements(db, uid)
    for expected in ("degenerate", "quant", "broke", "casino_75", "wager_5k", "nw_250k", "invisible_tier"):
        assert expected in got
    db.close()

    # Equip Degenerate title + Galaxy vector avatar + Invisible name color
    r_eq = env.post("/account/customize", data={
        "csrf_token": tok, "profile_title": "degenerate", "profile_avatar": "av_250k", "profile_name_color": "nc_invisible",
    }, follow_redirects=True)
    assert "Profile appearance updated!" in r_eq.get_data(as_text=True)

    # Leaderboard shows clickable link to /u/alice, colored title, vector SVG, and nc-invisible
    lb = env.get("/leaderboard").get_data(as_text=True)
    assert "/u/alice" in lb and "Degenerate" in lb and "nc-invisible" in lb and "av-svg" in lb

    # Public player profile /u/alice renders stats and net worth chart
    ru = env.get("/u/alice")
    assert ru.status_code == 200
    uhtml = ru.get_data(as_text=True)
    assert "worth-chart" in uhtml and "Degenerate" in uhtml and "nc-invisible" in uhtml and "Net worth history" in uhtml
