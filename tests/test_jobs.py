import json
import os
import re
import sys
import tempfile
from datetime import datetime, timedelta

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ["MAMS_DB"] = os.path.join(tempfile.mkdtemp(), "test_jobs.db")

import app as appmod  # noqa: E402
import jobs  # noqa: E402


@pytest.fixture
def env(monkeypatch, tmp_path):
    old_db = appmod.DB_PATH
    appmod.DB_PATH = str(tmp_path / "jobs.db")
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


def test_welfare_and_job_mutually_exclusive_same_day(env):
    uid = make_user("lazy", balance=1000.0)
    login(env, "lazy")

    r0 = env.get("/jobs")
    assert r0.status_code == 200
    tok = csrf(r0)

    # Collect Ⓜ50 welfare
    rw = env.post("/jobs/welfare", data={"csrf_token": tok}, follow_redirects=True)
    assert "welfare check" in rw.get_data(as_text=True).lower()

    db = appmod.connect()
    assert db.execute("SELECT balance FROM users WHERE id = ?", (uid,)).fetchone()["balance"] == 1050.0
    # Cannot ALSO start a job shift on the same day
    with pytest.raises(appmod.TradeError, match="already collected Welfare"):
        appmod.start_job_shift(db, uid, "quant")
    # Cannot collect welfare again via /bonus either
    assert appmod.claim_welfare(db, uid) is False
    db.close()


def test_quant_shift_accuracy_firing_and_rank_persistence(env):
    uid = make_user("quanter", balance=1000.0)
    login(env, "quanter")
    r0 = env.get("/jobs")
    tok = csrf(r0)

    # Verify 200 dynamically-scaled procedural Quant problems are ALWAYS exact integers & never repeat within a run
    seen = []
    for r_i in range(1, 6):
        for c_i in (0, 5, 10, 16):
            p = jobs.next_quant_problem(r_i, c_i, seen=seen)
            assert isinstance(p["answer"], int)
            assert p["prompt"] not in seen
            seen.append(p["prompt"])

    # Verify 2nd-attempt half-credit recovery & zero extra penalty on attempt 2 miss/skip
    st_r = jobs.new_quant_state(1, now_ts=100.0)
    ans1 = st_r["current"]["answer"]
    r1 = jobs.grade_quant_answer(st_r, str(ans1 + 1), now_ts=101.0)
    assert r1["outcome"] == "retry" and r1["attempt"] == 2 and st_r["wrong"] == 0
    r2 = jobs.grade_quant_answer(st_r, str(ans1), now_ts=102.0)
    assert r2["outcome"] == "recovered" and r2["is_fast"] is False and r2["eff_score"] == 0.5
    ans2 = st_r["current"]["answer"]
    r3 = jobs.grade_quant_answer(st_r, str(ans2 + 1), now_ts=103.0)
    assert r3["outcome"] == "retry"
    r4 = jobs.grade_quant_answer(st_r, str(ans2 + 2), now_ts=104.0)
    assert r4["outcome"] == "wrong" and st_r["wrong"] == 1  # only 1 wrong total, NOT 2!

    # First Quant shift requires the one-time no-calculator honor pledge
    r_no_pledge = env.post("/jobs/start", data={"csrf_token": tok, "career": "quant"}, follow_redirects=True)
    assert "Honor Pledge" in r_no_pledge.get_data(as_text=True)

    # Start a Quant shift with the pledge checked
    rs = env.post("/jobs/start", data={"csrf_token": tok, "career": "quant", "pledge": "1"}, follow_redirects=True)
    assert "Clocked in for Wall Street Quant" in rs.get_data(as_text=True)

    # Cannot collect welfare after starting a shift
    db = appmod.connect()
    assert db.execute("SELECT quant_pledged FROM users WHERE id = ?", (uid,)).fetchone()["quant_pledged"] == 1
    assert appmod.claim_welfare(db, uid) is False

    # Silent tab-switch tracking increments tab_leaves without affecting pay/XP
    rb = env.post("/jobs/tab-blur", data={"csrf_token": tok}, headers={"X-Requested-With": "fetch"})
    assert rb.status_code == 200 and rb.get_json()["ok"] is True
    rb2 = env.post("/jobs/tab-blur", data={"csrf_token": tok}, headers={"X-Requested-With": "fetch"})
    assert rb2.status_code == 200 and rb2.get_json()["ok"] is True

    # Answer 15 problems accurately using exact server answers (instant -> hits Rank 1 max_q=15 -> auto-finishes!)
    auto_finished = False
    for _ in range(15):
        row = db.execute("SELECT state FROM job_shifts WHERE user_id = ? AND status = 'active'", (uid,)).fetchone()
        ans = json.loads(row["state"])["current"]["answer"]
        ra = env.post("/jobs/action", data={"csrf_token": tok, "answer": str(ans)},
                      headers={"X-Requested-With": "fetch"})
        js = ra.get_json()
        assert ra.status_code == 200 and js["correct"] is True and js["fast"] is True
        if js.get("finished"):
            auto_finished = True
            break
    assert auto_finished is True
    db.close()

    # Reload /jobs and confirm Company Directory + flawless max payout (exact Rank 1 cap = Ⓜ350, never above!)
    rf = env.get("/jobs")
    html = rf.get_data(as_text=True)
    assert "Company Directory" in html and "quanter" in html

    db = appmod.connect()
    car = db.execute("SELECT * FROM user_careers WHERE user_id = ? AND career = 'quant'", (uid,)).fetchone()
    assert car["xp"] == 2 and car["total_shifts"] == 1 and car["total_earned"] == 350.0

    # Verify MD (Rank 5) curve: 10/20 ≈ Ⓜ295, 15/20 ≈ Ⓜ426, 19/20 ≈ Ⓜ631, 20/20 flawless = exact Ⓜ1,000 + flawless_md outcome
    md = jobs.CAREERS["quant"]["ranks"][4]
    p10, *_ = jobs.settle_quant_shift({"correct": 10, "wrong": 0, "retry_correct": 0, "attempt": 1, "fast_solves": 0}, md)
    p15, *_ = jobs.settle_quant_shift({"correct": 15, "wrong": 0, "retry_correct": 0, "attempt": 1, "fast_solves": 0}, md)
    p19, *_ = jobs.settle_quant_shift({"correct": 19, "wrong": 0, "retry_correct": 0, "attempt": 1, "fast_solves": 0}, md)
    p20, _, out20, _, _ = jobs.settle_quant_shift({"correct": 20, "wrong": 0, "retry_correct": 0, "attempt": 1, "fast_solves": 20}, md)
    assert 280.0 <= p10 <= 315.0 and 400.0 <= p15 <= 445.0 and 600.0 <= p19 <= 700.0 and p20 == 1000.0 and out20 == "flawless_md"
    sh = db.execute("SELECT tab_leaves FROM job_shifts WHERE user_id = ?", (uid,)).fetchone()
    assert sh["tab_leaves"] == 2

    # Verify Admin page shows the tab-switch log for quanter
    db.execute("UPDATE users SET is_admin = 1 WHERE id = ?", (uid,))
    db.commit()
    db.close()
    r_adm = env.get("/admin")
    adm_html = r_adm.get_data(as_text=True)
    assert "Job Integrity" in adm_html and "quanter" in adm_html

    # Test -3 XP demotion penalty math (never drops below 0; near threshold demotes 1 rank, deep stays in rank)
    new_xp, old_r, new_r, _ = jobs.apply_xp_delta("quant", 7, -3)
    assert new_xp == 4 and old_r["rank"] == 2 and new_r["rank"] == 1
    new_xp2, old_r2, new_r2, _ = jobs.apply_xp_delta("quant", 45, -3)
    assert new_xp2 == 42 and old_r2["rank"] == 5 and new_r2["rank"] == 5


def test_doctor_er_triage_unpaid_residency_and_graduation_bonus(env):
    uid = make_user("doc", balance=1000.0)
    db = appmod.connect()

    # Shift 1 at Med Student (0 XP) -> Ⓜ0 unpaid even when flawless (handles both 1-step & 2-step trauma patients)!
    st = jobs.new_doctor_state(1)
    for p in st["patients"]:
        for step_t in p["steps"]:
            ok, _ = jobs.treat_doctor_patient(st, p["id"], step_t, p["arrive"] + 1.0)
            assert ok is True
    pay, dxp, outcome, _, clean = jobs.settle_doctor_shift(st, jobs.CAREERS["doctor"]["ranks"][0], 60.0)
    assert pay == 0.0 and dxp == 1 and clean is True

    # Malpractice (2+ Code Blues) -> -3 XP and Ⓜ0 pay
    st_bad = jobs.new_doctor_state(3)
    pay_b, dxp_b, out_b, _, _ = jobs.settle_doctor_shift(st_bad, jobs.CAREERS["doctor"]["ranks"][2], 60.0)
    assert pay_b == 0.0 and dxp_b == -3 and out_b == "fired"

    # Crossing into Chief of Surgery (49 -> 50 XP) awards +Ⓜ500 signing bonus
    nx, old_r, new_r, bonus = jobs.apply_xp_delta("doctor", 49, 1)
    assert nx == 50 and old_r["rank"] == 4 and new_r["rank"] == 5 and bonus == 500.0
    db.close()


def test_swe_pings_at_10_22_34_46_58_and_auto_settle(env):
    uid = make_user("coder", balance=1000.0)
    st = jobs.new_swe_state(1)
    assert [p["minute"] for p in st["pings"]] == [10, 22, 34, 46, 58]
    assert st["pings"][-1]["close_sec"] == 3600  # finishes right on the hour!

    # Early submission rejected; exact typing inside window succeeds
    ok_early, _ = jobs.submit_swe_ping(st, 0, st["pings"][0]["sentence"], 300)
    assert ok_early is False
    for p in st["pings"]:
        ok, _ = jobs.submit_swe_ping(st, p["index"], p["sentence"], p["open_sec"] + 30)
        assert ok is True
    pay, dxp, out, _, clean = jobs.settle_swe_shift(st, jobs.CAREERS["swe"]["ranks"][0])
    assert pay == 100.0 and dxp == 2 and out == "fast" and clean is True

    # Auto-settle expired SWE shift when tab is closed
    db = appmod.connect()
    sid = appmod.start_job_shift(db, uid, "swe")
    past_start = (datetime.now() - timedelta(hours=2)).strftime("%Y-%m-%d %H:%M:%S")
    past_end = (datetime.now() - timedelta(hours=1)).strftime("%Y-%m-%d %H:%M:%S")
    db.execute("UPDATE job_shifts SET started_at = ?, ends_at = ? WHERE id = ?", (past_start, past_end, sid))
    db.commit()
    settled = appmod.settle_due_jobs(db)
    assert settled == 1
    row = db.execute("SELECT status, outcome, payout FROM job_shifts WHERE id = ?", (sid,)).fetchone()
    # 0/5 pings answered -> PIP (-3 XP) + Ⓜ25 severance
    assert row["status"] == "done" and row["outcome"] == "fired" and row["payout"] == 25.0
    db.close()


def test_job_cosmetics_unlocks_and_directory(env):
    uid = make_user("boss", balance=1000.0)
    db = appmod.connect()
    now = appmod.now_str()
    # Max out SWE (20 XP) + 10 shifts + 3 firings + 1 flawless MD 20/20 shift -> unlocks Rubber Duck, C-Suite Platinum, E*mployment, On a PIP & 20/20 Savant set!
    db.execute(
        "INSERT INTO user_careers (user_id, career, xp, total_shifts, clean_shifts, firings, total_earned, updated_at) "
        "VALUES (?, 'swe', 20, 12, 10, 3, 2500.0, ?)", (uid, now)
    )
    db.execute(
        "INSERT INTO job_shifts (user_id, career, shift_date, status, started_at, ends_at, state, payout, xp_delta, outcome, summary, finished_at) "
        "VALUES (?, 'quant', '2026-01-01', 'done', ?, ?, '{}', 1000.0, 2, 'flawless_md', 'FLAWLESS 20/20', ?)",
        (uid, now, now, now),
    )
    db.commit()
    got, prog = appmod.unlocked_achievements_with_progress(db, uid)
    for k in ("jobs_10", "swe_r5", "any_career_r5", "fired_3", "quant_flawless_20"):
        assert k in got
        assert k in prog
    db.close()

    login(env, "boss")
    rj = env.get("/jobs")
    assert "L7 Principal" in rj.get_data(as_text=True) and "boss" in rj.get_data(as_text=True)

    rp = env.get("/profile")
    r_eq = env.post("/account/customize", data={
        "csrf_token": csrf(rp), "profile_title": "savant_20", "profile_avatar": "av_savant_20", "profile_name_color": "nc_savant",
    }, follow_redirects=True)
    assert "Profile appearance updated!" in r_eq.get_data(as_text=True)


def test_employment_is_shown_near_the_top_of_both_profile_pages(env):
    uid = make_user("worker")
    other = make_user("viewer")
    db = appmod.connect()
    db.execute("INSERT INTO user_careers (user_id, career, xp, total_shifts, clean_shifts, total_earned, updated_at) "
               "VALUES (?, 'doctor', 31, 9, 3, 1234.5, ?)", (uid, appmod.now_str()))
    db.commit()
    emp = appmod.employment_summary(db, uid, with_today=True)
    assert emp["main"]["key"] == "doctor" and emp["main"]["rank"]["title"] == "Attending Physician"
    assert emp["today"] == "open" and emp["shifts"] == 9 and emp["earned"] == 1234.5
    db.close()

    login(env, "worker")
    mine = env.get("/profile").get_data(as_text=True)
    assert "Employment" in mine and "Attending Physician" in mine and "Work today's shift →" in mine
    assert mine.index("Employment") < mine.index("Titles, Profile Pictures")
    public = env.get("/u/worker").get_data(as_text=True)
    assert public.index("Employment") < public.index("Net worth history")
    assert "Ⓜ1,234.50" in public

    env.post("/jobs/welfare", data={"csrf_token": csrf(env.get("/jobs"))})
    assert "Done for today" in env.get("/profile").get_data(as_text=True)

    login(env, "viewer")
    page = env.get("/u/worker").get_data(as_text=True)
    assert "Attending Physician" in page and "Work today's shift →" not in page


def test_admins_are_told_when_the_server_runs_older_code_than_the_files(env, monkeypatch):
    db = appmod.connect()
    uid = make_user("boss")
    db.execute("UPDATE users SET is_admin = 1 WHERE id = ?", (uid,))
    db.commit()
    db.close()
    login(env, "boss")
    assert "still running old code" not in env.get("/").get_data(as_text=True)
    monkeypatch.setattr(appmod, "RUNNING_COMMIT", "0000000")
    monkeypatch.setattr(appmod, "_disk_commit", {"at": 0.0, "value": ""})
    page = env.get("/").get_data(as_text=True)
    if appmod.git_commit():  # only when the tests run from a git checkout
        assert "still running old code" in page and "0000000" in page


def test_job_title_in_the_account_menu_and_on_profile_and_portfolio(env):
    uid = make_user("worker")
    login(env, "worker")
    assert "Get a job" in env.get("/").get_data(as_text=True)
    db = appmod.connect()
    db.execute("INSERT INTO user_careers (user_id, career, xp, total_shifts, total_earned, updated_at) "
               "VALUES (?, 'swe', 8, 4, 650, ?)", (uid, appmod.now_str()))
    db.commit()
    db.close()
    home = env.get("/").get_data(as_text=True)
    assert 'class="menu-job"' in home and "L5 Senior SWE" in home   # in the account menu
    assert "Employment" in env.get("/portfolio").get_data(as_text=True)
    prof = env.get("/u/worker").get_data(as_text=True)
    assert 'class="profile-job"' in prof and "Earned from jobs" in prof


def test_version_page_and_footer_stamp(env):
    r = env.get("/version")
    assert r.status_code == 200
    info = r.get_json()
    assert info["assets"] == appmod.ASSET_VERSION and "code_folder" not in info
    assert "Version " in env.get("/how-it-works").get_data(as_text=True)


def test_top_bar_is_decluttered(env):
    make_user("worker")
    login(env, "worker")
    home = env.get("/").get_data(as_text=True)
    bar = home[home.index('<header class="topbar">'):home.index("</header>")]
    nav = bar[bar.index('<nav class="nav desk-only"'):bar.index("</nav>")]
    assert ">Jobs" in nav and ">Loans" not in nav
    assert "job-chip" not in bar and "bonus-btn" not in bar and "data-winter-toggle " not in bar
    assert "Get a job" in bar and ">Loans" in bar   # both now in the account menu
