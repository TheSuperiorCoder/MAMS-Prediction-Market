"""MAMS Prediction Market — bet virtual MAMS Bucks on Mass Academy events."""

import hashlib
import hmac
import itertools
import json
import logging
import math
import os
import random
import re
import secrets
import sqlite3
import smtplib
import socket
import ssl
import sys
import threading
import time
from datetime import date, datetime, timedelta
import email.utils
import gzip
from email.message import EmailMessage
from functools import wraps
import urllib.error
import urllib.request
from urllib.parse import urlencode, urlsplit

from flask import (Flask, abort, flash, g, jsonify, make_response, redirect, render_template,
                   request, session, url_for, current_app, has_app_context, has_request_context)
from werkzeug.middleware.proxy_fix import ProxyFix
from werkzeug.security import check_password_hash, generate_password_hash

import brackets
import casino
import credit
import eventlog
import jobs
import lmsr
import ratelimit
import security

# All times (closing times, daily bonus reset) use school time, even on servers that run in UTC.
os.environ["TZ"] = os.environ.get("MAMS_TZ", "America/New_York")
if hasattr(time, "tzset"):
    time.tzset()

# Set MAMS_PRODUCTION=1 when hosted on HTTPS behind a proxy (e.g. PythonAnywhere).
PRODUCTION = os.environ.get("MAMS_PRODUCTION") == "1"

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
INSTANCE_DIR = os.path.join(BASE_DIR, "instance")
os.makedirs(INSTANCE_DIR, exist_ok=True)
DB_PATH = os.environ.get("MAMS_DB", os.path.join(INSTANCE_DIR, "mams.db"))

STARTING_BALANCE = 1000.0
DAILY_BONUS = jobs.WELFARE_AMOUNT
MIN_BET = 1.0
MAX_TRADE_VALUE = 1e9  # the largest amount (coins to spend or shares to sell) a trade or quote accepts
CURRENCY = "MAMS Bucks"
ADMIN_USERNAMES = {u.strip().lower() for u in os.environ.get("MAMS_ADMINS", "").split(",") if u.strip()}
# LMSR liquidity ("b") for a yes/no market. Higher = prices swing less per bet. At 1000, on a 50/50 market:
#   Ⓜ100 -> 55%,  Ⓜ500 -> 70%,  Ⓜ1000 (a whole starting balance) -> 82%.
# Markets with more outcomes scale up (see market_b) so a bet moves an 8-way market about as much as a 2-way one.
# The most the house can lose on a market is b * ln(outcomes), about Ⓜ693 here; fine for play money.
BASE_LIQUIDITY = 1000.0


def market_b(n_outcomes):
    return BASE_LIQUIDITY * math.log2(max(n_outcomes, 2))
MIN_RULES_LENGTH = 20
DISPUTE_WINDOW = timedelta(hours=2)  # how long traders can challenge a proposed result
DISPUTE_HOURS = int(DISPUTE_WINDOW.total_seconds() // 3600)
# Making a market costs CREATION_FEE (refunded if you withdraw your proposal, kept if it's rejected), and everyone
# else pays the market's creator ENTRY_FEE on their first bet in it. Good markets that attract traders earn their
# creator money; flooding the site with junk proposals costs money.
CREATION_FEE = 10.0
ENTRY_FEE = 10.0
# Whoever makes a market must also bet at least this much on it, so they have skin in the game.
CREATOR_MIN_BET = 10.0
# Late-trading fee, to discourage piling in once the answer is nearly known:
#   fee = LATE_FEE_RATE x shares traded x P x (1 - P) x T
# P is the trade's average price per share; T depends on how long is left before betting closes.
# P(1 - P) is tiny near 100¢, which would let people snipe near-certain outcomes cheaply, so buys pay the larger of
# that and LATE_SNIPE_RATE x shares x P^2 x T (about 10% of the bet at 100¢ in the last 30 minutes).
LATE_FEE_RATE = 0.07
LATE_SNIPE_RATE = 0.017
LATE_FEE_TIERS = [  # (less than this much time left, T), checked in order
    (timedelta(minutes=30), 6.0),
    (timedelta(hours=1), 4.0),
    (timedelta(hours=2), 2.0),
]  # more than 2 hours left: T = 0, no fee. Keep these sorted from shortest to longest.


CATEGORIES = ["Academics", "Competitions", "Sports", "Events", "Campus Life", "Weather", "Stocks", "Other"]
# Moving-Line Over/Under markets: contract price stays 50/50 (2x payout), and bets move the line itself.
# The exact line is stored and used for all the maths; it is only rounded to 1 decimal place when shown.
LINE_STEP_PRESETS = (0.2, 0.5, 1.0, 2.0, 5.0, 10.0)
DEFAULT_LINE_STEP = 1.0
# Over/Under markets in Stocks with a ticker resolve themselves from the closing price (see "stock over/unders").
# MAMS_STOCK_AUTO=0 turns the automatic price checks off.
STOCK_AUTO = os.environ.get("MAMS_STOCK_AUTO", "1") != "0"
EPS = 1e-9
# Player loans: lenders pick the amount, a flat interest rate (percent of the amount) and how many days until it's due.
LOAN_MIN = 1.0
LOAN_MAX_RATE = 100.0
LOAN_MAX_DAYS = 30
# Borrowing limits and what happens when a loan isn't paid back (see the loans section below).
LOAN_CREDIT_FLOOR = 500.0   # anyone can owe at least this much in total...
LOAN_CREDIT_RATIO = 5.0     # ...or this many times cash + bets - debts, whichever is more (times the credit multiplier)
LOAN_MAX_ACTIVE = 5         # running loans as a borrower
LOAN_GRACE_DAYS = 2         # after the due date, before lenders may sell or take over the borrower's bets
LOAN_LATE_FEE = 0.10        # added to what's still owed when a loan goes past its due date, then again at the start of
                            # each further day it stays unpaid (compounding) until the grace period ends; goes to the lender
# Weekly lottery: 3 distinct digits from 1..8 (336 globally unique codes per week), drawn Fridays at 2:45 PM.
LOTTERY_DIGITS = "12345678"
LOTTERY_LEN = 3
LOTTERY_ALL_CODES = tuple("".join(p) for p in itertools.permutations(LOTTERY_DIGITS, LOTTERY_LEN))
# A ticket's price scales with the pot (a big pot makes each ticket worth more, so it costs more) and with how many
# tickets the buyer already holds this week (each one adds LOTTERY_HOLD_PRICE_RATE to the next one's price), so the
# rich can't just buy up the 336 numbers. Within one purchase every ticket is priced in turn, so buying 10 at once
# costs the same as buying them one at a time.
LOTTERY_BASE_PRICE = 100.0         # the lowest a ticket ever costs
LOTTERY_POT_PRICE_RATE = 1 / 250   # ...or 0.4% of the pot, whichever is more (a full set of 336 then costs more than
                                   # the pot, so tickets stay a gamble rather than a sure thing)
LOTTERY_HOLD_PRICE_RATE = 0.03     # +3% of that per ticket already held this week
# Players worth less than LOTTERY_DISCOUNT_BELOW pay LOTTERY_DISCOUNT_RATE of the price (half). The pot only gets
# what they pay, so the discount doesn't create money; the ticket still wins full prizes.
LOTTERY_DISCOUNT_BELOW = 1000.0
LOTTERY_DISCOUNT_RATE = 0.5
LOTTERY_SELLBACK_SHARE = 0.5       # an open ticket sells back for (and counts in net worth at) half what it cost
# Prizes come only out of the pot (ticket sales, fees with nobody else to go to, rollovers): no money is created.
# Each winning tier gets this share of the pot, split equally among its winning tickets; a tier nobody wins rolls
# its share over to next week.
LOTTERY_TIER_SHARES = {
    "jackpot": 0.60,     # all 3 in exact order
    "match1000": 0.25,   # all 3 right numbers, wrong order (the key predates shares; it isn't Ⓜ1,000 any more)
    "match100": 0.15,    # any 2 numbers in any order, or any 1 number in the exact right position
}
LOTTERY_TIER_NAMES = {"jackpot": "Jackpot", "match1000": "All 3, any order", "match100": "2 numbers or 1 exact spot"}
LOTTERY_MAX_PER_USER = 100        # max tickets one player can buy in a single weekly draw
LOTTERY_DRAW_WEEKDAY = 4          # Friday (Monday = 0)
LOTTERY_DRAW_HOUR = 14            # 2:45 PM school time
LOTTERY_DRAW_MINUTE = 45
# Casino (slots and blackjack). Players can bet anything up to their balance, borrowed money included. Whatever a player loses
# on a game goes into the weekly lottery pot; winnings are paid by the house.
CASINO_LIMITS = ((30, 60), (300, 3600))  # games started per user: 30 a minute, 300 an hour
OWNER_USERNAME = os.environ.get("MAMS_OWNER", "Kaushik").strip()
# Optional. When set, the owner account only gets owner powers once it has confirmed this email address, so if the
# database is ever reset, whoever signs up first with the owner's username doesn't become owner.
OWNER_EMAIL = os.environ.get("MAMS_OWNER_EMAIL", "").strip()
LOGIN_CODE_LIFETIME = 10 * 60
LOGIN_CODE_RESEND_DELAY = 60  # at most one code a minute per account, and per email address
EMAIL_CLAIM_HOURS = 24  # an unconfirmed sign-up holds its email this long, so nobody else can sign up with it
LOGIN_CODE_MAX_ATTEMPTS = 5
USERNAME_RE = re.compile(r"^[A-Za-z0-9_.-]{3,20}$")
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def _secret_key():
    if os.environ.get("SECRET_KEY"):
        return os.environ["SECRET_KEY"]
    path = os.path.join(INSTANCE_DIR, "secret_key")
    if not os.path.exists(path):
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)  # readable by the server's account only
        with os.fdopen(fd, "w") as f:
            f.write(secrets.token_hex(32))
    with open(path) as f:
        return f.read().strip()


app = Flask(__name__)
app.config.update(SECRET_KEY=_secret_key(), PERMANENT_SESSION_LIFETIME=timedelta(days=30),
                  SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Lax",
                  SESSION_COOKIE_SECURE=PRODUCTION,
                  # the biggest real form is a few KB; refuse anything huge before it's parsed or hashed
                  MAX_CONTENT_LENGTH=256 * 1024)
if PRODUCTION:
    # Trust the hosting proxy's X-Forwarded-For / -Proto so we see real visitor IPs and HTTPS.
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1)

eventlog.configure(app.logger, os.environ.get("MAMS_LOG_DIR") or os.path.join(os.path.dirname(os.path.abspath(DB_PATH)), "logs"))
log = logging.getLogger("mams")

# Simple in-memory rate limiting (one server process is plenty for a school site).
# Limits are generous because a whole school can share one public IP address.
# Rate-limit counters live in their own SQLite file next to the database (see ratelimit.py), so they survive a reload
# and are shared by every worker process. MAMS_RATE_DB moves it.
def rate_db_path():
    return os.environ.get("MAMS_RATE_DB") or os.path.join(os.path.dirname(os.path.abspath(DB_PATH)), "ratelimits.db")


TRADE_LIMITS = ((60, 60), (600, 3600))  # trades per user: 60 a minute, 600 an hour
PROPOSE_LIMIT = (10, 3600)              # market proposals per user per hour
# heavy read-only pages (leaderboard, all loans, credit pages): per account when logged in, per IP otherwise. The
# per-IP figure is higher because a whole school can share one address.
HEAVY_PAGE_LIMITS = {"user": (60, 60), "ip": (240, 60)}
# Every request, whatever the endpoint, on top of the stricter limits above. (limit, window seconds)
#   user:   logged in, per account
#   device: logged out, per browser, for a browser whose device cookie has logged into some account before
#   ip:     everything else logged out (no cookie, a new one, or a made-up one), per IP. A whole school shares an
#           address, so someone flooding this only slows down brand-new visitors, not people who've used the site.
#   static: static files (a page load fetches several), per account/known browser, else per IP
GLOBAL_LIMITS = {"user": (300, 60), "device": (300, 60), "ip": (1200, 60), "static": (3000, 60)}


def rate_limited(key, limit, window_seconds):
    """Count a hit on `key`; True (and not counted) if it already had `limit` hits in the last `window_seconds`."""
    return ratelimit.hit(rate_db_path(), key, limit, window_seconds)


def clear_rate_limits():
    """Forget every counter (tests, and starting afresh)."""
    ratelimit.clear_all(rate_db_path())


# ---------------------------------------------------------------- database

def connect():
    db = sqlite3.connect(DB_PATH, isolation_level=None, timeout=10)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys = ON")
    db.execute("PRAGMA temp_store = MEMORY")
    db.execute("PRAGMA cache_size = -16000")
    return db


def get_db():
    if "db" not in g:
        g.db = connect()
    return g.db


@app.teardown_appcontext
def close_db(_exc):
    db = g.pop("db", None)
    if db is not None:
        flush_events(db)
        db.close()


# ---------------------------------------------------------------- event log

def _short(value, n):
    return str(value if value is not None else "").replace("\n", " ").replace("\r", " ")[:n]


def log_event(kind, user=None, detail="", severity=None, user_id=None, username=None):
    """Record something that happened: a row in the event log (Admin -> Events) and a line in the server log.
    `user` is a row/dict with id and username; if omitted the logged-in user (if any) is used. It never raises and
    never holds up a request: if it's called inside an open transaction the row is queued and written afterwards, so
    a rollback can't lose it and it can't wait on its own lock. Never put secrets in `detail`."""
    try:
        default_sev, label = eventlog.EVENTS.get(kind, ("info", kind))
        sev = severity if severity in eventlog.SEVERITIES else default_sev
        if user is None and user_id is None and username is None and has_request_context():
            user = g.get("user")
        if user is not None:
            user_id, username = user["id"], user["username"]
        ip = ua = did = rid = path = ""
        if has_request_context():
            ip, ua = _short(request.remote_addr, 64), _short(request.headers.get("User-Agent", ""), 300)
            did, rid, path = g.get("device_id", ""), g.get("request_id", ""), _short(request.path, 200)
        row = (time.time(), kind, sev, user_id, _short(username, 40), ip, ua, did, rid, path, _short(detail, 600))
        log.log(eventlog.LEVELS[sev], "event=%s user=%s ip=%s %s", kind, username or "-", ip or "-", _short(detail, 300))
        if not has_app_context():
            return
        db = get_db()
        if db.in_transaction:
            g.setdefault("pending_events", []).append(row)
        else:
            _insert_event(db, row)
    except Exception:
        try:
            log.exception("could not record event %s", kind)
        except Exception:
            pass


def _insert_event(db, row):
    db.execute("INSERT INTO security_events (created_at, kind, severity, user_id, username, ip, ua, device_id, "
               "request_id, path, detail) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", row)


def flush_events(db):
    """Write events that were queued while a transaction was open."""
    try:
        pending = g.pop("pending_events", None)
    except RuntimeError:
        return
    for row in pending or []:
        try:
            _insert_event(db, row)
        except sqlite3.Error:
            log.exception("could not write queued event %s", row[1])


@app.before_request
def start_request():
    g.request_id = secrets.token_hex(4)
    g.started = time.time()


def device_has_logged_in(did):
    """Has a browser with this device cookie ever signed up, logged in or confirmed an email? A made-up cookie
    can't pass: real ones are random, HttpOnly and never shown to anyone."""
    return get_db().execute("SELECT 1 FROM login_events WHERE event IN ('login', 'signup', 'verify') "
                            "AND device_id = ? LIMIT 1", (did,)).fetchone() is not None


@app.before_request
def global_rate_limit():
    """Refuse floods on any endpoint before doing any work (it runs ahead of the database hooks). The account comes
    from the signed session cookie, so this needs no database lookup."""
    if session.get("uid"):
        who, bucket = ("user", session["uid"]), "user"
    else:
        did = request.cookies.get(DEVICE_COOKIE, "")
        if re.fullmatch(r"[0-9a-f]{32}", did) and device_has_logged_in(did):
            who, bucket = ("device", did), "device"
        else:
            who, bucket = ("ip", request.remote_addr), "ip"
    if request.endpoint in PWA_ENDPOINTS:
        bucket = "static"
    key, (limit, window) = ("all", bucket) + who, GLOBAL_LIMITS[bucket]
    if rate_limited(key, limit, window):
        if not rate_limited(("flood-logged",) + key, 1, window):  # one event per flood per minute, not per request
            log_event("page_throttled", detail=f"site-wide limit: {request.method} {request.path}")
        if request.path.startswith("/api/"):
            return jsonify(ok=False, error="Too many requests. Wait a minute and try again."), 429, \
                {"Retry-After": str(window)}
        return "Too many requests. Wait a minute and try again.", 429, {"Retry-After": str(window)}


SLOW_REQUEST = 3.0  # seconds


@app.after_request
def finish_request(resp):
    rid = g.get("request_id")
    if rid:
        resp.headers["X-Request-ID"] = rid
    took = time.time() - g.get("started", time.time())
    if took > SLOW_REQUEST and request.endpoint not in PWA_ENDPOINTS:
        log_event("slow_request", detail=f"{request.method} {request.path} took {took:.1f}s")
    try:
        if g.get("pending_events") and "db" in g:
            flush_events(g.db)
    except Exception:
        log.exception("could not flush events")
    return resp


# Columns added after the first release. schema.sql only creates missing tables, so databases
# created earlier get these through ALTER TABLE (see migrate).
NEW_COLUMNS = {
    # session_gen: bumping it signs a user out everywhere (password change/reset).
    "users": [("session_gen", "INTEGER NOT NULL DEFAULT 0"),
              ("email", "TEXT"), ("email_verified", "INTEGER NOT NULL DEFAULT 0"),
              # email_canonical: the email with dots/+tags/aliases removed (security.normalize_email), so one
              # mailbox is one account. held: read-only until an admin approves (see user_risk).
              ("email_canonical", "TEXT"), ("held", "INTEGER NOT NULL DEFAULT 0"),
              ("profile_title", "TEXT NOT NULL DEFAULT ''"),
              ("profile_avatar", "TEXT NOT NULL DEFAULT ''"),
              ("profile_name_color", "TEXT NOT NULL DEFAULT ''"),
              # net worth already taxed (see collect_income_tax); NULL until first seen
              ("tax_mark", "REAL"),
              ("quant_pledged", "INTEGER NOT NULL DEFAULT 0")],
    "comments": [("hidden", "INTEGER NOT NULL DEFAULT 0")],
    "login_challenges": [("email", "TEXT")],  # the address being confirmed
    "markets": [("rules_source", "TEXT NOT NULL DEFAULT ''"), ("rules_otherwise", "TEXT NOT NULL DEFAULT ''"),
                ("proposed_outcome_id", "INTEGER"), ("proposed_by", "INTEGER"), ("proposed_at", "TEXT"),
                ("finalizes_at", "TEXT"), ("resolved_by", "INTEGER"),
                # Over/Under markets: the line, an optional unit ("%", "minutes"), and the measured result.
                ("ou_line", "REAL"), ("ou_unit", "TEXT NOT NULL DEFAULT ''"), ("ou_result", "REAL"),
                ("featured", "INTEGER NOT NULL DEFAULT 0"),
                # money left in the pot after paying Ⓜ1 per winning share, shared out among the winners
                ("leftover_paid", "REAL NOT NULL DEFAULT 0"),
                # Stocks over/unders: the ticker and the date whose close settles it; stock_status is '' while
                # the checker is watching, else push | error | manual (handed to the admins); stock_note says why.
                ("stock_ticker", "TEXT"), ("stock_date", "TEXT"),
                ("stock_status", "TEXT NOT NULL DEFAULT ''"), ("stock_note", "TEXT NOT NULL DEFAULT ''"),
                # Moving-Line Over/Under markets: line_step non-NULL enables 50/50 fixed-price moving line.
                ("line_step", "REAL"), ("line_min", "REAL"), ("line_max", "REAL"),
                # line_anchor: the opening line; line_pressure: Over stakes minus Under stakes of the open bets.
                # The line is always line_for_pressure(): anchor plus a bell-curve-damped move (see there).
                ("line_anchor", "REAL"), ("line_pressure", "REAL NOT NULL DEFAULT 0"),
                # a bracket game's "who wins" market (see ensure_bracket_markets): outcome 0 is the game's first team
                ("bracket_id", "INTEGER"), ("bracket_game", "INTEGER")],
    "proposals": [("rules_source", "TEXT NOT NULL DEFAULT ''"), ("rules_otherwise", "TEXT NOT NULL DEFAULT ''"),
                  ("ou_line", "REAL"), ("ou_unit", "TEXT NOT NULL DEFAULT ''"),
                  ("fee", "REAL NOT NULL DEFAULT 0"),  # creation fee paid, refunded on withdrawal
                  # the proposer's opening bet, held until approval (refunded if rejected or withdrawn)
                  ("stake", "REAL NOT NULL DEFAULT 0"), ("stake_pick", "INTEGER"),
                  ("stake_label", "TEXT NOT NULL DEFAULT ''"),
                  ("stock_ticker", "TEXT"), ("stock_date", "TEXT"),
                  ("line_step", "REAL"), ("line_min", "REAL"), ("line_max", "REAL")],
    # via: 'loan' marks shares handed from a borrower to their lender to pay off an overdue loan
    "trades": [("via", "TEXT"), ("side", "TEXT NOT NULL DEFAULT 'for'")],
    "limit_orders": [("side", "TEXT NOT NULL DEFAULT 'for'"), ("target_line", "REAL")],
    "lottery_draws": [("market_id", "INTEGER REFERENCES markets(id)"),
                      ("casino_inflows", "REAL NOT NULL DEFAULT 0"),
                      ("casino_net", "REAL NOT NULL DEFAULT 0"),  # net house profit (bet - payout) this draw
                      ("tax_inflows", "REAL NOT NULL DEFAULT 0")],  # income tax paid into this draw
    # min_score: an offer only borrowers with at least this credit score may take
    "loans": [("min_score", "INTEGER"),
              # late_at: when the first late fee was added; penalty: all late fees so far; late_fees: how many
              ("late_at", "TEXT"), ("penalty", "REAL NOT NULL DEFAULT 0"),
              ("late_fees", "INTEGER NOT NULL DEFAULT 0")],
    "job_shifts": [("tab_leaves", "INTEGER NOT NULL DEFAULT 0")],
}


def migrate(db):
    """Add any columns an older database is missing. Safe to run repeatedly."""
    for table, columns in NEW_COLUMNS.items():
        have = {r["name"] for r in db.execute(f"PRAGMA table_info({table})")}
        for name, decl in columns:
            if name not in have:
                db.execute(f"ALTER TABLE {table} ADD COLUMN {name} {decl}")
    # clarifications.admin_id used to be NOT NULL; deleting an admin's account needs it nullable. SQLite can't
    # drop a constraint in place, so rebuild the table (once).
    cols = {r["name"]: r for r in db.execute("PRAGMA table_info(clarifications)")}
    if cols and cols["admin_id"]["notnull"]:
        db.execute("BEGIN IMMEDIATE")
        db.execute("CREATE TABLE clarifications_new (id INTEGER PRIMARY KEY AUTOINCREMENT, "
                   "market_id INTEGER NOT NULL REFERENCES markets(id), admin_id INTEGER REFERENCES users(id), "
                   "body TEXT NOT NULL, created_at TEXT NOT NULL)")
        db.execute("INSERT INTO clarifications_new (id, market_id, admin_id, body, created_at) "
                   "SELECT id, market_id, admin_id, body, created_at FROM clarifications")
        db.execute("DROP TABLE clarifications")
        db.execute("ALTER TABLE clarifications_new RENAME TO clarifications")
        db.execute("CREATE INDEX IF NOT EXISTS idx_clarifications_market ON clarifications(market_id)")
        db.execute("COMMIT")
    # positions used to have PRIMARY KEY (user_id, outcome_id); add `side` ('for' | 'against') to support
    # betting against an outcome in multiple-choice markets.
    pcols = {r["name"] for r in db.execute("PRAGMA table_info(positions)")}
    if pcols and "side" not in pcols:
        db.execute("BEGIN IMMEDIATE")
        db.execute("CREATE TABLE positions_new (user_id INTEGER NOT NULL REFERENCES users(id), "
                   "outcome_id INTEGER NOT NULL REFERENCES outcomes(id), "
                   "side TEXT NOT NULL DEFAULT 'for', shares REAL NOT NULL DEFAULT 0, "
                   "cost REAL NOT NULL DEFAULT 0, PRIMARY KEY (user_id, outcome_id, side))")
        db.execute("INSERT INTO positions_new (user_id, outcome_id, side, shares, cost) "
                   "SELECT user_id, outcome_id, 'for', shares, cost FROM positions")
        db.execute("DROP TABLE positions")
        db.execute("ALTER TABLE positions_new RENAME TO positions")
        db.execute("COMMIT")
    # offers made under the older credit system kept their minimum score in min_credit
    if "min_credit" in {r["name"] for r in db.execute("PRAGMA table_info(loans)")}:
        db.execute("UPDATE loans SET min_score = min_credit WHERE min_score IS NULL AND min_credit > 0")
    # one account per confirmed email
    db.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_users_email ON users(email COLLATE NOCASE) "
               "WHERE email_verified = 1")


def backfill_security(db):
    """Fill in the canonical email and the email ledger for accounts that existed before alt detection, and flag
    accounts whose emails turn out to be the same mailbox. It never adds a unique index (two old accounts that
    collapse to one address would make start-up fail); uniqueness is enforced in code for new emails instead.
    A problem here is logged and skipped: it must never stop the site from starting."""
    try:
        rows = db.execute("SELECT id, username, email, created_at FROM users WHERE email_verified = 1 "
                          "AND email IS NOT NULL AND email_canonical IS NULL ORDER BY id").fetchall()
        for r in rows:
            _, canon = security.normalize_email(r["email"])
            if canon:
                db.execute("UPDATE users SET email_canonical = ? WHERE id = ?", (canon, r["id"]))
                db.execute("INSERT OR IGNORE INTO email_ledger (canonical, first_username, status, created_at) "
                           "VALUES (?, ?, 'active', ?)", (canon, r["username"], time.time()))
        for dup in db.execute("SELECT email_canonical FROM users WHERE email_canonical IS NOT NULL "
                              "GROUP BY email_canonical HAVING COUNT(*) > 1").fetchall():
            ids = db.execute("SELECT id, username FROM users WHERE email_canonical = ?", (dup["email_canonical"],)).fetchall()
            for u in ids:
                others = ", ".join(o["username"] for o in ids if o["id"] != u["id"])
                db.execute(
                    "INSERT OR IGNORE INTO user_risk (user_id, score, level, reasons, links, status, updated_at) "
                    "VALUES (?, 60, 'high', ?, '{}', 'flagged', ?)",
                    (u["id"], json.dumps([[60, "email", f"Shares an email with {others}"]]), time.time()))
        security.prune(db)
    except Exception:  # any failure at all: this runs at import time and must never stop the site starting
        logging.getLogger("mams").exception("Security backfill failed; continuing without it.")


def require_emails_once(db):
    """When confirmed emails were introduced, everyone was signed out once so they'd be asked for one on their next
    log-in. Recorded in site_settings so it only ever happens once."""
    if db.execute("SELECT 1 FROM site_settings WHERE key = 'emails_logout_done'").fetchone():
        return
    db.execute("BEGIN IMMEDIATE")
    db.execute("UPDATE users SET session_gen = session_gen + 1")
    db.execute("INSERT INTO site_settings (key, value, updated_at) VALUES ('emails_logout_done', '1', datetime('now'))")
    db.execute("COMMIT")


def deepen_liquidity(db):
    """Bring unsettled markets created with lower liquidity up to the current setting. Every share count the
    market maker holds is scaled by the same factor, so each market's prices stay exactly where they are; only
    future bets move them less. Nobody's shares or balance change. Safe to run repeatedly."""
    db.execute("BEGIN IMMEDIATE")
    try:
        for m in db.execute("SELECT id, b FROM markets WHERE status = 'open'").fetchall():
            n = db.execute("SELECT COUNT(*) FROM outcomes WHERE market_id = ?", (m["id"],)).fetchone()[0]
            target = market_b(n)
            if m["b"] < target - 1e-9:
                factor = target / m["b"]
                db.execute("UPDATE outcomes SET shares = shares * ? WHERE market_id = ?", (factor, m["id"]))
                db.execute("UPDATE markets SET b = ? WHERE id = ?", (target, m["id"]))
        db.execute("COMMIT")
    except Exception:
        db.execute("ROLLBACK")
        raise


def backfill_activity(db):
    """The first time the activity log exists, fill it with past trades so nobody's history starts empty."""
    if db.execute("SELECT 1 FROM activity LIMIT 1").fetchone():
        return
    db.execute(
        "INSERT INTO activity (user_id, kind, amount, balance_after, market_id, market_title, detail, created_at) "
        "SELECT t.user_id, CASE WHEN t.shares > 0 THEN 'buy' ELSE 'sell' END, ROUND(-t.amount, 2), NULL, "
        "t.market_id, m.question, "
        "(CASE WHEN t.shares > 0 THEN 'Bought ' ELSE 'Sold ' END) || printf('%.2f', ABS(t.shares)) "
        "|| ' shares of “' || o.label || '”', t.created_at "
        "FROM trades t JOIN markets m ON m.id = t.market_id JOIN outcomes o ON o.id = t.outcome_id ORDER BY t.id")


def shorten_dispute_windows(db):
    """If DISPUTE_WINDOW was made shorter, bring results that are already waiting in a challenge window onto the new
    deadline: proposed time + DISPUTE_WINDOW. Deadlines only ever move earlier, so this is safe to run repeatedly.
    Anything now past its deadline finalizes on the next request (unless someone has disputed it)."""
    db.execute("BEGIN IMMEDIATE")
    try:
        for m in db.execute("SELECT id, proposed_at, finalizes_at FROM markets WHERE status = 'open' "
                            "AND proposed_outcome_id IS NOT NULL AND proposed_at IS NOT NULL "
                            "AND finalizes_at IS NOT NULL").fetchall():
            deadline = (datetime.fromisoformat(m["proposed_at"]) + DISPUTE_WINDOW).strftime("%Y-%m-%d %H:%M:%S")
            if deadline < m["finalizes_at"]:
                db.execute("UPDATE markets SET finalizes_at = ? WHERE id = ?", (deadline, m["id"]))
        db.execute("COMMIT")
    except Exception:
        db.execute("ROLLBACK")
        raise


# defined before init_db(), which runs while this module is still loading
def now_str():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def mark_loan_rules_start(db):
    """Record when lenders were first allowed to collect from a borrower's bets. A loan that was already running then
    gets its grace period counted from that moment, so nobody is seized on terms they never saw. A new database has
    no such loans, so its start is the beginning of time."""
    if db.execute("SELECT 1 FROM site_settings WHERE key = 'loans_v2_at'").fetchone():
        return
    running = db.execute("SELECT 1 FROM loans WHERE status = 'active' LIMIT 1").fetchone()
    db.execute("INSERT INTO site_settings (key, value, updated_at) VALUES ('loans_v2_at', ?, datetime('now'))",
               (now_str() if running else "1970-01-01 00:00:00",))


def mark_compound_late_fees(db):
    """Late fees used to be added once; now they compound daily through the grace period. Loans that were already
    overdue when that changed keep the single fee they got, so nobody is charged on terms they never saw."""
    if db.execute("SELECT 1 FROM site_settings WHERE key = 'late_fees_daily_at'").fetchone():
        return
    db.execute("UPDATE loans SET late_fees = ? WHERE late_at IS NOT NULL AND late_fees = 0", (LOAN_GRACE_DAYS,))
    db.execute("INSERT INTO site_settings (key, value, updated_at) VALUES ('late_fees_daily_at', ?, datetime('now'))",
               (now_str(),))


def next_lottery_draw_dt(after=None):
    """The next Friday at 2:45 PM school time strictly after `after`."""
    ref = after or datetime.now()
    days_ahead = (LOTTERY_DRAW_WEEKDAY - ref.weekday()) % 7
    cand = (ref + timedelta(days=days_ahead)).replace(
        hour=LOTTERY_DRAW_HOUR, minute=LOTTERY_DRAW_MINUTE, second=0, microsecond=0
    )
    if cand <= ref:
        cand += timedelta(days=7)
    return cand


def _insert_lottery_market(db, draws_at):
    """Create the weekly 'Will the lottery jackpot be won?' Yes/No market inside the caller's transaction (or standalone)."""
    d = datetime.fromisoformat(draws_at)
    question = f"Will the weekly lottery jackpot be won on {d.strftime('%b')} {d.day}?"
    desc = ("Resolves YES if at least one ticket matches all 3 winning numbers in exact order "
            "in this week's Friday 2:45 PM lottery draw.")
    src = "The site's Weekly Lottery draw result."
    otherwise = ("If nobody matches all 3 numbers in exact order (the pot rolls over), this resolves NO. "
                 "Resolves automatically when the draw runs.")
    b = market_b(2)
    cur = db.execute(
        "INSERT INTO markets (question, description, category, b, closes_at, created_by, created_at, "
        "rules_source, rules_otherwise) VALUES (?, ?, 'Events', ?, ?, NULL, ?, ?, ?)",
        (question, desc, b, draws_at, now_str(), src, otherwise),
    )
    mid = cur.lastrowid
    # Start at ~20% YES / 80% NO (matches ~67/336 tickets/week) rather than 50/50.
    init_yes = 0.20
    no_seed = round(b * math.log((1.0 - init_yes) / init_yes), 2)
    db.execute("INSERT INTO outcomes (market_id, label, shares, position) VALUES (?, 'Yes', 0.0, 0)", (mid,))
    db.execute("INSERT INTO outcomes (market_id, label, shares, position) VALUES (?, 'No', ?, 1)", (mid, no_seed))
    db.execute("INSERT INTO price_history (market_id, prices, created_at) VALUES (?, ?, ?)",
               (mid, json.dumps([init_yes, round(1.0 - init_yes, 5)]), now_str()))
    return mid


def ensure_open_lottery_draw(db, starting_pot=None):
    """Return the active open lottery draw, creating one (and its linked Yes/No market) if none exists."""
    row = db.execute("SELECT * FROM lottery_draws WHERE status = 'open' ORDER BY id DESC LIMIT 1").fetchone()
    if row is not None:
        if row["market_id"] is None:
            mid = _insert_lottery_market(db, row["draws_at"])
            db.execute("UPDATE lottery_draws SET market_id = ? WHERE id = ?", (mid, row["id"]))
            row = db.execute("SELECT * FROM lottery_draws WHERE id = ?", (row["id"],)).fetchone()
        return row
    pot = 0.0 if starting_pot is None else max(0.0, cents(starting_pot))
    now = now_str()
    draws_at = next_lottery_draw_dt().strftime("%Y-%m-%d %H:%M:%S")
    mid = _insert_lottery_market(db, draws_at)
    cur = db.execute(
        "INSERT INTO lottery_draws (opens_at, draws_at, status, pot, market_id) VALUES (?, ?, 'open', ?, ?)",
        (now, draws_at, pot, mid),
    )
    return db.execute("SELECT * FROM lottery_draws WHERE id = ?", (cur.lastrowid,)).fetchone()


def lottery_ticket_price(pot, held, rate=1.0):
    """What the next ticket costs someone who already holds `held` tickets this week, with `pot` in the pot.
    `rate` is what share of the price they pay (see lottery_price_rate)."""
    base = max(LOTTERY_BASE_PRICE, float(pot) * LOTTERY_POT_PRICE_RATE)
    return cents(base * (1 + LOTTERY_HOLD_PRICE_RATE * held) * rate)


def lottery_price_rate(db, user_id):
    """The share of the ticket price this player pays: LOTTERY_DISCOUNT_RATE if they're worth under
    LOTTERY_DISCOUNT_BELOW, else all of it."""
    worth = net_worths(db).get(user_id)
    return LOTTERY_DISCOUNT_RATE if worth is not None and worth < LOTTERY_DISCOUNT_BELOW - EPS else 1.0


def lottery_price_schedule(pot, held, count, rate=1.0):
    """Prices of the next `count` tickets, one after another (each sale adds to the pot and to what's held)."""
    prices, pot = [], float(pot)
    for i in range(max(0, count)):
        p = lottery_ticket_price(pot, held + i, rate)
        prices.append(p)
        pot += p
    return prices


def lottery_sellback(price):
    return floor_cents(float(price) * LOTTERY_SELLBACK_SHARE)


def add_to_lottery_pot(db, amount, source="fee"):
    """Add `amount` to the active lottery draw's pot. Call inside a transaction (or standalone)."""
    amt = cents(amount)
    if amt < 0.01:
        return
    draw = ensure_open_lottery_draw(db)
    col = {"ticket": "ticket_sales", "admin": "admin_adjust", "casino": "casino_inflows",
           "tax": "tax_inflows"}.get(source, "fee_inflows")
    db.execute(
        f"UPDATE lottery_draws SET pot = ROUND(pot + ?, 2), {col} = ROUND({col} + ?, 2) WHERE id = ?",
        (amt, amt, draw["id"]),
    )


# How the line moves. Near the opening line, Ⓜ100 moves it about one step, as before. Its speed per Ⓜ then falls off
# along a bell-shaped curve (sech) the further it gets from the opening line, so each extra step costs more: moving it
# 10 steps (one "spread") takes about Ⓜ1,200, 20 steps Ⓜ3,600, 30 steps Ⓜ10,000, 40 steps Ⓜ27,000. One big bet
# can't throw the line to the far end any more. The line is a function of the money in open bets alone
# (line_for_pressure), so cashing a bet out exactly undoes its push.
LINE_SPREAD_STEPS = 10
LINE_DEPTH = 100.0 * LINE_SPREAD_STEPS  # Ⓜ that move the line one spread near the opening line (before damping)
LINE_TAIL = math.sqrt(math.pi / 2)      # win-chance curve: as steep as a normal curve at the line, with fat tails


def backfill_line_pressure(db):
    """Moving-line markets from before the bell-curve model: record the money in their open bets as pressure, and
    pick the anchor that keeps their current line exactly where it is."""
    rows = db.execute("SELECT * FROM markets WHERE line_step IS NOT NULL AND line_anchor IS NULL").fetchall()
    for m in rows:
        p = db.execute("SELECT COALESCE(SUM(CASE WHEN side = 'over' THEN stake ELSE -stake END), 0) FROM line_bets "
                       "WHERE market_id = ? AND status = 'open'", (m["id"],)).fetchone()[0]
        p = round(p + 0.0, 2)
        anchor = float(m["ou_line"]) - LINE_SPREAD_STEPS * float(m["line_step"]) * math.asinh(p / LINE_DEPTH)
        db.execute("UPDATE markets SET line_anchor = ?, line_pressure = ? WHERE id = ?", (anchor, p, m["id"]))


def init_db():
    db = connect()
    with open(os.path.join(BASE_DIR, "schema.sql")) as f:
        db.executescript(f.read())
    migrate(db)
    backfill_line_pressure(db)
    mark_loan_rules_start(db)
    mark_compound_late_fees(db)
    backfill_security(db)
    require_emails_once(db)
    deepen_liquidity(db)
    backfill_activity(db)
    shorten_dispute_windows(db)
    ensure_open_lottery_draw(db)
    db.close()


def email_csv_path():
    """people.csv lives next to the database (instance/ on the server, which git ignores)."""
    return os.path.join(os.path.dirname(os.path.abspath(DB_PATH)), "people.csv")


def write_email_csv(db):
    """Keep instance/people.csv (name,email for every account; blank until confirmed) up to date."""
    import csv
    rows = db.execute("SELECT username, CASE WHEN email_verified = 1 THEN email ELSE '' END FROM users "
                      "ORDER BY username COLLATE NOCASE").fetchall()
    tmp = email_csv_path() + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)  # names and emails: server account only
    with os.fdopen(fd, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(["name", "email"])
        w.writerows([tuple(csv_safe(v) for v in r) for r in rows])
    os.chmod(tmp, 0o600)
    os.replace(tmp, email_csv_path())


def csv_safe(value):
    """Spreadsheets run cells starting with = + - @ as formulas; a leading ' makes them plain text."""
    value = value or ""
    return "'" + value if value[:1] in ("=", "+", "-", "@", "\t", "\r") else value


def login_code_hash(username, code):
    value = f"{username.casefold()}:{code}".encode()
    return hmac.new(app.config["SECRET_KEY"].encode(), value, hashlib.sha256).hexdigest()


class EmailError(RuntimeError):
    """An email couldn't be sent. `reason` is a short, secret-free explanation for the logs and the admin event log;
    `permanent` means retrying won't help (bad key, unverified sender, rejected recipient)."""

    def __init__(self, reason, permanent=False):
        super().__init__(reason)
        self.reason, self.permanent = reason, permanent


def email_settings():
    """Where email goes, from the environment. MAMS_EMAIL_BACKEND is `smtp` (default), `resend` or `console`.
    `resend` is Resend's SMTP service: host smtp.resend.com, user `resend`, and the API key as the password
    (MAMS_RESEND_API_KEY). Anything else is plain SMTP from MAMS_SMTP_*. Port 465/2465 uses implicit TLS; other ports
    (587, 2587, 25) start plain and upgrade with STARTTLS."""
    backend = os.environ.get("MAMS_EMAIL_BACKEND", "smtp").strip().lower()
    env = os.environ.get
    if backend == "resend":
        host = env("MAMS_SMTP_HOST", "smtp.resend.com").strip()
        user = env("MAMS_SMTP_USERNAME", "resend").strip()
        password = (env("MAMS_RESEND_API_KEY") or env("MAMS_SMTP_PASSWORD") or "").strip()
    else:
        host, user, password = env("MAMS_SMTP_HOST", "").strip(), env("MAMS_SMTP_USERNAME", ""), env("MAMS_SMTP_PASSWORD", "")
    try:
        port = int(env("MAMS_SMTP_PORT", "587"))
    except ValueError:
        port = 587
    try:
        timeout = float(env("MAMS_SMTP_TIMEOUT", "15"))
    except ValueError:
        timeout = 15.0
    sender = env("MAMS_SMTP_FROM", user if "@" in user else "").strip()
    return {"backend": backend, "host": host, "port": port, "user": user, "password": password,
            "sender": sender, "timeout": timeout}


def _smtp_error(e):
    """Turn an smtplib/socket exception into an EmailError with a plain-English reason (never including secrets)."""
    if isinstance(e, smtplib.SMTPAuthenticationError):
        return EmailError("SMTP login rejected: check the API key / password", permanent=True)
    if isinstance(e, smtplib.SMTPSenderRefused):
        return EmailError("sender address refused: verify the From domain with your email provider", permanent=True)
    if isinstance(e, smtplib.SMTPRecipientsRefused):
        return EmailError("recipient address refused by the mail server", permanent=True)
    if isinstance(e, smtplib.SMTPResponseException):
        return EmailError(f"mail server replied {e.smtp_code}", permanent=500 <= e.smtp_code < 600)
    if isinstance(e, (smtplib.SMTPServerDisconnected, ConnectionError)):
        return EmailError("mail server dropped the connection")
    if isinstance(e, (socket.timeout, TimeoutError)):
        return EmailError("mail server timed out")
    if isinstance(e, socket.gaierror):
        return EmailError("couldn't find the mail server (check MAMS_SMTP_HOST)", permanent=True)
    if isinstance(e, ssl.SSLError):
        return EmailError("TLS error talking to the mail server (check MAMS_SMTP_PORT)")
    return EmailError(f"{type(e).__name__} while sending")


def send_email(recipient, subject, text, html=None):
    """Send one email through the configured backend. Retries once on a dropped connection or timeout. Raises
    EmailError with a safe `reason` on failure. Returns a short description of what happened for the logs."""
    if app.config.get("TESTING"):
        raise EmailError("Email delivery is disabled during automated tests.", permanent=True)
    cfg = email_settings()
    if cfg["backend"] == "console":
        current_app.logger.warning("LOCAL EMAIL to %s: %s | %s", recipient, subject, text)
        return "console"
    if not cfg["host"] or not cfg["sender"]:
        raise EmailError("SMTP host and sender (MAMS_SMTP_FROM) must be configured before email can be sent.",
                         permanent=True)
    if cfg["backend"] == "resend" and not cfg["password"]:
        raise EmailError("MAMS_RESEND_API_KEY isn't set", permanent=True)
    message = EmailMessage()
    message["Subject"], message["From"], message["To"] = subject, cfg["sender"], recipient
    message["Message-ID"] = email.utils.make_msgid(domain=cfg["sender"].rsplit("@", 1)[-1].rstrip("> ") or None)
    message["Date"] = email.utils.formatdate(localtime=True)
    message.set_content(text)
    if html:
        message.add_alternative(html, subtype="html")
    last = None
    for attempt in (1, 2):
        started = time.time()
        try:
            ctx = ssl.create_default_context()
            if cfg["port"] in (465, 2465):
                server = smtplib.SMTP_SSL(cfg["host"], cfg["port"], timeout=cfg["timeout"], context=ctx)
            else:
                server = smtplib.SMTP(cfg["host"], cfg["port"], timeout=cfg["timeout"])
            with server:
                server.ehlo()
                if cfg["port"] not in (465, 2465):
                    server.starttls(context=ctx)
                    server.ehlo()
                if cfg["user"]:
                    server.login(cfg["user"], cfg["password"])
                server.send_message(message)
            return f"{cfg['backend']} via {cfg['host']}:{cfg['port']} in {int((time.time() - started) * 1000)} ms" \
                + (" (2nd try)" if attempt == 2 else "")
        except EmailError:
            raise
        except (smtplib.SMTPException, OSError) as e:
            last = _smtp_error(e)
            current_app.logger.warning("email attempt %d to %s failed: %s", attempt, cfg["host"], last.reason)
            if last.permanent:
                break
    raise last


def send_login_code_email(recipient, code):
    if not app.config.get("TESTING") and email_settings()["backend"] == "console":
        current_app.logger.warning("LOCAL VERIFICATION CODE for %s: %s", recipient, code)  # local development only
        return "console"
    text = (f"Your MAMS Prediction Market verification code is {code}. "
            "It expires in 10 minutes. If you did not request it, you can ignore this email.")
    html = ("<div style=\"font-family:system-ui,Segoe UI,Arial,sans-serif;max-width:420px;margin:auto;padding:24px\">"
            "<h2 style=\"margin:0 0 12px\">Confirm your email</h2>"
            "<p>Enter this code on the MAMS Prediction Market page:</p>"
            f"<p style=\"font-size:32px;font-weight:700;letter-spacing:6px;margin:16px 0\">{code}</p>"
            "<p style=\"color:#666\">It expires in 10 minutes. If you didn't ask for it, you can ignore this email.</p></div>")
    return send_email(recipient, "Your MAMS Prediction Market verification code", text, html)


init_db()


# ---------------------------------------------------------------- helpers

def parse_dt(s):
    return datetime.fromisoformat(s)


def cents(x):
    return round(x + 0.0, 2)


def floor_cents(x):
    """Round down to a whole cent, the way a sale is paid out (check_trade)."""
    return math.floor(x * 100 + 1e-9) / 100


def market_state(m):
    """open | closed (past close date, awaiting a proposed result) | proposed (result proposed, challenge window
    running) | resolved | cancelled. `bundle` upgrades proposed to disputed when a challenge is waiting."""
    if m["status"] in ("resolved", "cancelled"):
        return m["status"]
    if m["proposed_outcome_id"] is not None:
        return "proposed"
    return "closed" if datetime.now() >= parse_dt(m["closes_at"]) else "open"


def is_binary(labels):
    return [x.lower() for x in labels] == ["yes", "no"]


# ---------------------------------------------------------------- over/under

def fmt_number(x):
    """85.0 -> '85', 50.5 -> '50.5', 1200 -> '1,200'."""
    return f"{x:,.4f}".rstrip("0").rstrip(".")


def ou_text(line, unit):
    """The line with its unit: '85%', '90 minutes', '50.5'."""
    unit = (unit or "").strip()
    return fmt_number(line) + ((" " + unit) if unit and unit[0].isalnum() else unit)


def ou_labels(line, unit):
    """Over is always first, Under second."""
    text = ou_text(line, unit)
    return [f"Over {text}", f"Under {text}"]


def parse_ou(f):
    """Read the line and unit from a form. Returns (line, unit, error)."""
    try:
        line = float(str(f.get("ou_line", "")).replace(",", "").strip())
        if not math.isfinite(line) or abs(line) >= 1e9:
            raise ValueError
    except ValueError:
        return None, "", "Enter the over/under line as a number, like 85 or 50.5."
    return line, f.get("ou_unit", "").strip()[:15], None


# ---------------------------------------------------------------- moving-line markets

def is_moving_line(m):
    """True if market `m` is a 50/50 Moving-Line Over/Under market."""
    return m is not None and "line_step" in m.keys() and m["line_step"] is not None


def round_tenth(x):
    return round(float(x) + 0.0, 1)


def exact_line(x):
    """Clears float noise only. Stakes are whole cents and steps have 2 decimals, so no real movement is lost.
    Never round stored lines further: bets too small to move a rounded line could be split up for free profit."""
    return round(float(x) + 0.0, 8)


def line_text(line, unit, actual=None):
    """A moving line as shown to people: 1 decimal place. Once the result is known, a line that would look tied
    with it but isn't is shown in full, so a win or loss never looks like a push."""
    shown = round_tenth(line)
    if actual is not None and shown == round_tenth(actual) and abs(line - actual) >= 1e-9:
        return f"{line:,.8f}".rstrip("0").rstrip(".") + ou_text(0, unit)[1:]
    return ou_text(shown, unit)


def clamp_line(x, lo=None, hi=None):
    v = float(x)
    if lo is not None:
        v = max(float(lo), v)
    if hi is not None:
        v = min(float(hi), v)
    return exact_line(v)


def line_spread(m):
    return LINE_SPREAD_STEPS * float(m["line_step"])


def line_pressure(m):
    return float(m["line_pressure"] or 0.0) if "line_pressure" in m.keys() else 0.0


def line_anchor(m):
    a = m["line_anchor"] if "line_anchor" in m.keys() else None
    if a is not None:
        return float(a)
    # (not set yet: work it back from the current line, as backfill_line_pressure does)
    return float(m["ou_line"]) - line_spread(m) * math.asinh(line_pressure(m) / LINE_DEPTH)


def line_for_pressure(m, pressure):
    """The line when open Over stakes minus open Under stakes total `pressure`."""
    raw = line_anchor(m) + line_spread(m) * math.asinh(float(pressure) / LINE_DEPTH)
    return clamp_line(raw, m["line_min"], m["line_max"])


def line_win_chance(side, locked, line, spread):
    """Chance a bet locked at `locked` wins if the line `line` is right. Steep near the bet's line like a bell
    curve, but with fat tails, so a bet far behind keeps some value rather than dropping to nothing."""
    diff = (line - locked) if side == "over" else (locked - line)
    if abs(diff) < 1e-9:
        return 0.5
    return 0.5 + math.atan(LINE_TAIL * diff / spread) / math.pi


def parse_moving_line_fields(f):
    """Read starting line (1 decimal), unit, preset step, and optional min/max bounds. Returns (dict, error)."""
    line, unit, err = parse_ou(f)
    if err:
        return None, err
    line = round_tenth(line)
    raw_step = str(f.get("line_step", DEFAULT_LINE_STEP)).replace(",", "").strip()
    try:
        step = float(raw_step) if raw_step != "" else DEFAULT_LINE_STEP
        if not math.isfinite(step) or step < 0.01 or step > 1000.0:
            raise ValueError
        step = round(step, 2)
    except (TypeError, ValueError):
        return None, "Line move per Ⓜ100 must be a number between 0.01 and 1,000."
    lo = hi = None
    raw_min = str(f.get("line_min", "")).replace(",", "").strip()
    raw_max = str(f.get("line_max", "")).replace(",", "").strip()
    try:
        if raw_min != "":
            lo = round_tenth(float(raw_min))
            if not math.isfinite(lo) or abs(lo) >= 1e9:
                raise ValueError
        if raw_max != "":
            hi = round_tenth(float(raw_max))
            if not math.isfinite(hi) or abs(hi) >= 1e9:
                raise ValueError
    except ValueError:
        return None, "Min and max line bounds must be valid numbers."
    if lo is not None and hi is not None and lo >= hi:
        return None, "Minimum line must be less than maximum line."
    if lo is not None and line < lo:
        return None, f"Starting line ({fmt_number(line)}) can't be below the minimum ({fmt_number(lo)})."
    if hi is not None and line > hi:
        return None, f"Starting line ({fmt_number(line)}) can't be above the maximum ({fmt_number(hi)})."
    return {"ou_line": line, "ou_unit": unit, "line_step": step, "line_min": lo, "line_max": hi}, None


def quote_moving_line_bet(m, side, stake, balance=None, fee=0.0):
    """Price a 50/50 Moving-Line bet (side: 'over' | 'under'). The bet locks the current line, then moves it.
    Because the next bet gets the moved line, one player holding Over and Under at once could lock a gap between
    them that can't lose, so opposite_side_block() stops that."""
    if side not in ("over", "under"):
        raise TradeError("Pick Over or Under.")
    if not math.isfinite(stake) or stake > MAX_TRADE_VALUE:
        raise TradeError(f"Enter an amount up to {MAX_TRADE_VALUE:,.0f}.")
    stake = cents(stake)
    if stake < MIN_BET - EPS:
        raise TradeError(f"Minimum bet is Ⓜ{MIN_BET:.0f}.")
    cur = exact_line(m["ou_line"])
    pressure = cents(line_pressure(m) + (stake if side == "over" else -stake))
    new_line = line_for_pressure(m, pressure)
    locked = clamp_line(cur, m["line_min"], m["line_max"])
    shares = cents(stake * 2.0)
    late = late_fee(shares, 0.5, late_multiplier(m), buy=True)
    if balance is not None and stake + fee + late > balance + EPS:
        extras = [f"Ⓜ{stake:,.2f} bet"]
        if fee:
            extras.append(f"Ⓜ{fee:,.0f} entry fee")
        if late:
            extras.append(f"Ⓜ{late:,.2f} late trading fee")
        if len(extras) > 1:
            raise TradeError(f"You need Ⓜ{stake + fee + late:,.2f} ({' + '.join(extras)}) but have Ⓜ{balance:,.2f}.")
        raise TradeError(f"You don't have enough for that bet. Your balance is Ⓜ{balance:,.2f}.")
    return {
        "side": side, "stake": stake, "shares": shares, "current_line": cur,
        "locked_line": locked, "new_line": new_line, "pressure": pressure, "late": late, "fee": fee,
    }


def liquidate_line_bets(m, bets):
    """What cashing out all of `bets` (one player's open bets in market m) would pay right now, before any late fee.
    Each cash-out moves the line back and changes what the rest are worth, so they're cashed one after another, best
    first: this is what the player could actually get, not the sum of each bet's value on its own."""
    state = dict(m)
    left, total = list(bets), 0.0
    while left:
        q, best = max(((quote_moving_line_cashout(state, b, with_late=False), b) for b in left),
                      key=lambda x: x[0]["gross"])
        total += q["gross"]
        state["ou_line"], state["line_pressure"] = q["new_line"], q["pressure"]
        left.remove(best)
    return cents(total)


def quote_moving_line_cashout(m, bet, move_line=True, with_late=True):
    """Early cash-out value of an open Moving-Line bet: twice the stake times its win chance at the line as it will
    be once this bet's own push is taken back out, and never more than the stake.
    - Valuing at the line after your own push is removed means betting and cashing straight out gives back the
      stake and nothing more: your own bet can't make itself worth more.
    - Capping at the stake means no cash-out is ever a profit. A profit here would be farmable with a second
      account (one pushes the line, the other cashes out); winnings come from being right when the market settles.
    - The win chance has fat tails (line_win_chance), so a bet the line has run away from keeps some value."""
    stake = float(bet["stake"])
    side = bet["side"]
    if move_line:
        pressure = cents(line_pressure(m) - (stake if side == "over" else -stake))
        exit_line = line_for_pressure(m, pressure)
    else:
        pressure, exit_line = line_pressure(m), exact_line(m["ou_line"])
    p_win = line_win_chance(side, float(bet["locked_line"]), exit_line, line_spread(m))
    gross = min(cents(stake), floor_cents(2.0 * stake * p_win))
    late = (min(late_fee(2.0 * stake, p_win, late_multiplier(m), buy=False), gross)
            if (with_late and move_line and gross >= 0.01) else 0.0)
    return {"gross": gross, "late": late, "net": cents(gross - late), "p_win": p_win, "new_line": exit_line,
            "pressure": pressure}


# ---------------------------------------------------------------- stock over/unders
# Over/Under markets in the Stocks category with a ticker settle themselves: once betting has closed and the price
# date's official close is in, the result is proposed automatically (Over if the close is above the line) and then
# finalizes after the usual challenge window, so traders can still dispute a bad price. A close exactly on the line,
# an unknown ticker, or an admin withdrawing the automatic result hands the market back to the admins.

STOCK_CATEGORY = "Stocks"
TICKER_RE = re.compile(r"^[A-Z0-9][A-Z0-9.\-=^]{0,14}$")
STOCK_CHECK_EVERY = 60  # seconds between looks for stock markets that are ready to settle
STOCK_PRICE_URL = "https://query1.finance.yahoo.com/v8/finance/chart/{ticker}?{query}"
_stock_lock = threading.Lock()
_stock_last_check = 0.0


class StockNotFound(Exception):
    """The price source has never heard of this ticker."""


class StockFetchError(Exception):
    """The price source couldn't be reached or sent something unreadable. Try again later."""


def _epoch_day(seconds):
    """The calendar date `seconds` after the Unix epoch (already shifted to the exchange's time zone)."""
    return (datetime(1970, 1, 1) + timedelta(seconds=seconds)).date()


def fetch_stock_closes(ticker, start, end):
    """Daily closing prices for `ticker` from `start` to `end` (dates, inclusive) as a list of
    (date, close, final) in date order. `final` is False for a day whose trading session hasn't ended yet (its
    "close" is only the latest price). Raises StockNotFound or StockFetchError."""
    period1 = int(datetime.combine(start - timedelta(days=1), datetime.min.time()).timestamp())
    period2 = int(datetime.combine(end + timedelta(days=2), datetime.min.time()).timestamp())
    url = STOCK_PRICE_URL.format(ticker=urllib.request.quote(ticker, safe=""),
                                 query=urlencode({"period1": period1, "period2": period2, "interval": "1d",
                                                  "includePrePost": "false"}))
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"}),
                                    timeout=10) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        if e.code == 404:
            raise StockNotFound(ticker)
        raise StockFetchError(f"price source answered {e.code}")
    except (OSError, ValueError) as e:
        raise StockFetchError(str(e) or e.__class__.__name__)
    try:
        result = (data.get("chart") or {}).get("result") or []
        if not result:
            raise StockNotFound(ticker)
        r = result[0]
        off = int(r["meta"].get("gmtoffset") or 0)
        regular = (r["meta"].get("currentTradingPeriod") or {}).get("regular") or {}
        session_end = int(regular.get("end") or 0)
        closes = ((r.get("indicators") or {}).get("quote") or [{}])[0].get("close") or []
        stamps = r.get("timestamp") or []
    except (AttributeError, KeyError, IndexError, TypeError, ValueError):
        raise StockFetchError("unreadable price data")
    now = time.time()
    today = _epoch_day(now + off)  # the exchange's own date
    session_day = _epoch_day(session_end + off) if session_end else None
    bars = []
    for ts, close in zip(stamps, closes):
        if close is None:
            continue
        day = _epoch_day(ts + off)
        if not start <= day <= end:
            continue
        # A past day is settled. Today's bar only is once the regular session has been over for half an hour.
        final = day < today or (day == session_day and now >= session_end + 1800)
        bars.append((day, round(float(close), 2), final))
    return bars


def parse_ticker(text):
    """'$aapl ' -> 'AAPL'. Returns None if it doesn't look like a ticker."""
    t = (text or "").strip().upper().lstrip("$")
    return t if TICKER_RE.match(t) else None


def guess_ticker(question):
    """A likely ticker in a question ('$AAPL', '(TSLA)', 'NVDA stock'), to prefill the Stocks form."""
    m = (re.search(r"\$([A-Za-z]{1,5}(?:\.[A-Za-z])?)\b", question or "")
         or re.search(r"\(([A-Z]{1,5}(?:\.[A-Z])?)\)", question or "")
         or re.search(r"\b([A-Z]{2,5})\b(?= (?:stock|shares|close))", question or ""))
    return m.group(1).upper() if m else ""


STOCK_SESSION_END = (16, 0)  # 4:00 pm school time (New York), when US exchanges close


def earliest_price_date(closes_at):
    """The first date whose close is still unknown when betting stops: the closing day if betting stops by 4 pm,
    otherwise the day after."""
    return closes_at.date() + timedelta(days=0 if (closes_at.hour, closes_at.minute) <= STOCK_SESSION_END else 1)


PRICE_DATE_TOO_EARLY = ("Betting has to close before that day's closing price is known: pick a later price date, or "
                        "close betting by 4:00 pm on the price date.")


def read_stock_fields(f, closes_at):
    """The ticker and price date from a form, for a market whose betting closes at `closes_at` (datetime).
    The price date defaults to the first day whose close is unknown when betting stops and can't be earlier, or
    people could bet on a price they already know. Returns (ticker, date_str, error)."""
    ticker = parse_ticker(f.get("stock_ticker"))
    if ticker is None:
        return None, None, "Enter the stock's ticker symbol, like AAPL or BRK-B."
    raw = (f.get("stock_date") or "").strip()
    try:
        day = date.fromisoformat(raw) if raw else earliest_price_date(closes_at)
    except ValueError:
        return None, None, "Pick the date whose closing price settles the market."
    if day < earliest_price_date(closes_at):
        return None, None, PRICE_DATE_TOO_EARLY
    if day > closes_at.date() + timedelta(days=366):
        return None, None, "Pick a price date within a year of betting closing."
    return ticker, day.isoformat(), None


def check_ticker(ticker):
    """None if the ticker is known (or the price source can't be reached right now), else an error message."""
    try:
        fetch_stock_closes(ticker, date.today() - timedelta(days=10), date.today())
    except StockNotFound:
        return f"The price source doesn't know the ticker {ticker}. Check the symbol (e.g. BRK-B, not BRK.B)."
    except StockFetchError:
        pass  # can't tell right now; the checker reports it later if it's really wrong
    return None


def stock_rule_text(ticker, day, line, unit):
    """The settlement rule, as shown on the market page and in the clarification when a market moves to Stocks."""
    text = ou_text(line, unit)
    d = date.fromisoformat(day)
    return (f"Resolves automatically from {ticker}'s official closing price on {d.strftime('%a %b')} {d.day}, "
            f"{d.year} (or the next trading day's close, if the exchange is shut that day). Over wins if it closes "
            f"above {text}, Under if below. A close of exactly {text} is a push: an admin cancels the market and "
            f"everyone is refunded. The result is proposed automatically and can be disputed as usual.")


STOCK_DUE_SQL = ("status = 'open' AND category = ? AND stock_ticker IS NOT NULL AND ou_line IS NOT NULL "
                 "AND stock_status = '' AND proposed_outcome_id IS NULL AND closes_at <= ? AND stock_date <= ?")


def stock_markets_due(db):
    return db.execute(f"SELECT * FROM markets WHERE {STOCK_DUE_SQL} ORDER BY id",
                      (STOCK_CATEGORY, now_str(), date.today().isoformat())).fetchall()


def _stock_note(db, mid, note, status=""):
    db.execute("UPDATE markets SET stock_note = ?, stock_status = ? WHERE id = ?", (note[:300], status, mid))


def check_stock_markets(db, fetch=None):
    """Propose results for stock markets whose closing price is in. Safe to run at any time and from any thread.
    Returns how many results it proposed."""
    fetch = fetch or fetch_stock_closes
    proposed = 0
    for m in stock_markets_due(db):
        mid, ticker, day = m["id"], m["stock_ticker"], date.fromisoformat(m["stock_date"])
        if earliest_price_date(parse_dt(m["closes_at"])) > day:  # e.g. betting was reopened past the price date
            _stock_note(db, mid, f"Betting closed after {ticker}'s close on {day.isoformat()} was known, so people "
                                 "could bet on a known price. Resolve it by hand, or set a later price date.", "manual")
            continue
        try:
            bars = fetch(ticker, day, min(day + timedelta(days=14), date.today()))
        except StockNotFound:
            _stock_note(db, mid, f"The price source doesn't know {ticker}. Fix the ticker or resolve by hand.", "error")
            log_event("stock_check_failed", detail=f"market #{mid}: unknown ticker {ticker}")
            continue
        except StockFetchError as e:
            _stock_note(db, mid, f"Couldn't get {ticker}'s price yet ({e}). Will try again.")
            continue
        if not bars:
            _stock_note(db, mid, f"Waiting for {ticker}'s close on {day.isoformat()} or the next trading day.")
            continue
        bar_day, close, final = bars[0]
        if not final:
            _stock_note(db, mid, f"Waiting for {ticker}'s session on {bar_day.isoformat()} to end.")
            continue
        line, unit = m["ou_line"], m["ou_unit"]
        if close == line:
            _stock_note(db, mid, f"{ticker} closed at exactly {ou_text(close, unit)} on {bar_day.isoformat()}: a "
                                 "push. Cancel & refund the market.", "push")
            log_event("stock_push", detail=f"market #{mid}: {ticker} closed on the line")
            continue
        over, under = get_outcomes(db, mid)
        winner = over if close > line else under
        note = f"{ticker} closed at {ou_text(close, unit)} on {bar_day.isoformat()}."
        if auto_propose(db, mid, winner["id"], close, note):
            proposed += 1
            log_audit("result.propose", "market", mid, m["question"],
                      f"Automatic: {note} Proposed “{winner['label']}”.", system=True)
    return proposed


def auto_propose(db, market_id, outcome_id, actual, note):
    """Propose a stock market's result as the system (no admin), unless something changed meanwhile."""
    db.execute("BEGIN IMMEDIATE")
    try:
        m = db.execute(f"SELECT 1 FROM markets WHERE id = ? AND {STOCK_DUE_SQL}",
                       (market_id, STOCK_CATEGORY, now_str(), date.today().isoformat())).fetchone()
        if m is None:
            db.execute("ROLLBACK")
            return False
        now = datetime.now()
        db.execute("UPDATE markets SET proposed_outcome_id = ?, proposed_by = NULL, proposed_at = ?, finalizes_at = ?, "
                   "ou_result = ?, stock_note = ? WHERE id = ?",
                   (outcome_id, now.strftime("%Y-%m-%d %H:%M:%S"),
                    (now + DISPUTE_WINDOW).strftime("%Y-%m-%d %H:%M:%S"), actual, note, market_id))
        db.execute("UPDATE disputes SET handled_at = ? WHERE market_id = ? AND handled_at IS NULL",
                   (now_str(), market_id))
        db.execute("COMMIT")
        return True
    except Exception:
        db.execute("ROLLBACK")
        raise


def _run_stock_check():
    try:
        with app.app_context():
            check_stock_markets(get_db())
    except Exception:
        log.exception("stock market check failed")


def maybe_check_stocks(db):
    """Called on each request. At most every STOCK_CHECK_EVERY seconds, and only when a stock market is ready,
    fetch prices on a background thread so no visitor waits on the price source."""
    global _stock_last_check
    now = time.time()
    if now - _stock_last_check < STOCK_CHECK_EVERY or not STOCK_AUTO:
        return
    with _stock_lock:
        if now - _stock_last_check < STOCK_CHECK_EVERY:
            return
        _stock_last_check = now
    if db.execute(f"SELECT 1 FROM markets WHERE {STOCK_DUE_SQL} LIMIT 1",
                  (STOCK_CATEGORY, now_str(), date.today().isoformat())).fetchone():
        threading.Thread(target=_run_stock_check, name="stock-check", daemon=True).start()


def set_stock_market(db, market_id, ticker, day, admin_id):
    """Move an Over/Under market to Stocks so it resolves itself (or update its ticker/date). Posts a dated
    clarification with the new rule, since it changes how the market settles."""
    db.execute("BEGIN IMMEDIATE")
    try:
        m = db.execute("SELECT * FROM markets WHERE id = ?", (market_id,)).fetchone()
        if m is None or m["status"] != "open" or m["proposed_outcome_id"] is not None:
            raise TradeError("Only open markets without a proposed result can move to Stocks.")
        if m["ou_line"] is None:
            raise TradeError("Only Over/Under markets can resolve from a stock price. Convert it to Over/Under first.")
        if date.fromisoformat(day) < earliest_price_date(parse_dt(m["closes_at"])):
            raise TradeError(PRICE_DATE_TOO_EARLY)
        db.execute("UPDATE markets SET category = ?, stock_ticker = ?, stock_date = ?, stock_status = '', "
                   "stock_note = '' WHERE id = ?", (STOCK_CATEGORY, ticker, day, market_id))
        verb = "Updated" if m["stock_ticker"] else "Moved to Stocks"
        db.execute("INSERT INTO clarifications (market_id, admin_id, body, created_at) VALUES (?, ?, ?, ?)",
                   (market_id, admin_id, f"{verb}: " + stock_rule_text(ticker, day, m["ou_line"], m["ou_unit"]),
                    now_str()))
        db.execute("COMMIT")
    except Exception:
        db.execute("ROLLBACK")
        raise


def stop_stock_market(db, market_id, admin_id):
    """Stop a market resolving itself; admins resolve it by hand. It stays in the Stocks category."""
    m = db.execute("SELECT * FROM markets WHERE id = ?", (market_id,)).fetchone()
    if m is None or m["stock_ticker"] is None:
        raise TradeError("This market doesn't resolve from a stock price.")
    if m["status"] != "open":
        raise TradeError("This market is already settled.")
    db.execute("BEGIN IMMEDIATE")
    try:
        db.execute("UPDATE markets SET stock_ticker = NULL, stock_date = NULL, stock_status = '', stock_note = '' "
                   "WHERE id = ?", (market_id,))
        db.execute("INSERT INTO clarifications (market_id, admin_id, body, created_at) VALUES (?, ?, ?, ?)",
                   (market_id, admin_id, f"This market no longer resolves automatically from {m['stock_ticker']}'s "
                                         "price. An admin will propose the result.", now_str()))
        db.execute("COMMIT")
    except Exception:
        db.execute("ROLLBACK")
        raise


def open_disputes(db, market_id):
    return db.execute("SELECT d.*, u.username FROM disputes d JOIN users u ON u.id = d.user_id "
                      "WHERE d.market_id = ? AND d.handled_at IS NULL ORDER BY d.id", (market_id,)).fetchall()


def get_outcomes(db, market_id):
    return db.execute("SELECT * FROM outcomes WHERE market_id = ? ORDER BY position", (market_id,)).fetchall()


def _build_bundle(m, outs, stats, has_dispute):
    ml = is_moving_line(m)
    if ml:
        ps = [0.5, 0.5]
    elif m["status"] == "resolved":
        ps = [1.0 if o["id"] == m["resolved_outcome_id"] else 0.0 for o in outs]
    else:
        ps = lmsr.prices([o["shares"] for o in outs], m["b"])
    state = market_state(m)
    if state == "proposed" and has_dispute:
        state = "disputed"
    return {
        "m": m,
        "state": state,
        # "binary" = shown as a single chance % (Yes/No, and Over/Under where Over is outcome 0)
        "binary": is_binary([o["label"] for o in outs]) or m["ou_line"] is not None,
        "ou": ({"text": (line_text if ml else ou_text)(m["ou_line"], m["ou_unit"]),
                "result": None if m["ou_result"] is None else ou_text(m["ou_result"], m["ou_unit"])}
               if m["ou_line"] is not None else None),
        "moving_line": ({
            "line": round_tenth(m["ou_line"]),  # for display
            "exact": exact_line(m["ou_line"]),
            "text": line_text(m["ou_line"], m["ou_unit"]),
            "unit": m["ou_unit"] or "",
            "step": float(m["line_step"]),
            "min": m["line_min"],
            "max": m["line_max"],
        } if ml else None),
        # set when the market resolves itself from a stock's closing price
        "stock": ({"ticker": m["stock_ticker"], "date": m["stock_date"],
                   "rule": stock_rule_text(m["stock_ticker"], m["stock_date"], m["ou_line"], m["ou_unit"])}
                  if m["stock_ticker"] and m["ou_line"] is not None and m["category"] == STOCK_CATEGORY else None),
        "outcomes": [{"id": o["id"], "label": o["label"], "shares": o["shares"], "price": p}
                     for o, p in zip(outs, ps)],
        "volume": stats["volume"] if stats else 0,
        "traders": stats["traders"] if stats else 0,
    }


def bundle(db, m):
    """A market plus its outcomes and current prices, ready for templates."""
    outs = get_outcomes(db, m["id"])
    stats = db.execute(
        "SELECT COALESCE(SUM(ABS(amount)), 0) AS volume, COUNT(DISTINCT user_id) AS traders "
        "FROM trades WHERE market_id = ?", (m["id"],)).fetchone()
    has_dispute = market_state(m) == "proposed" and bool(open_disputes(db, m["id"]))
    return _build_bundle(m, outs, stats, has_dispute)


def bundle_many(db, market_rows):
    """Batch-build bundles for many markets in 3 queries instead of 2*M+1."""
    if not market_rows:
        return []
    mids = [m["id"] for m in market_rows]
    ph = ",".join("?" * len(mids))
    outs_by_mid = {mid: [] for mid in mids}
    for o in db.execute(f"SELECT * FROM outcomes WHERE market_id IN ({ph}) ORDER BY market_id, position", mids):
        outs_by_mid[o["market_id"]].append(o)
    stats_by_mid = {
        r["market_id"]: r
        for r in db.execute(
            f"SELECT market_id, COALESCE(SUM(ABS(amount)), 0) AS volume, COUNT(DISTINCT user_id) AS traders "
            f"FROM trades WHERE market_id IN ({ph}) GROUP BY market_id", mids
        )
    }
    disputed_mids = set()
    proposed_mids = [m["id"] for m in market_rows if market_state(m) == "proposed"]
    if proposed_mids:
        pph = ",".join("?" * len(proposed_mids))
        disputed_mids = {
            r["market_id"]
            for r in db.execute(
                f"SELECT DISTINCT market_id FROM disputes WHERE handled_at IS NULL AND market_id IN ({pph})",
                proposed_mids,
            )
        }
    return [
        _build_bundle(m, outs_by_mid[m["id"]], stats_by_mid.get(m["id"]), m["id"] in disputed_mids)
        for m in market_rows
    ]


TREND_TTL = 60  # seconds a market's sparkline is reused while it gets no new price snapshot
_trend_cache = {}  # (DB_PATH, market_id, points) -> (newest snapshot id, time cached, trend)
_trend_lock = threading.Lock()


def price_trends(db, market_ids, points=32):
    """_price_trends(), reusing each market's result until it gets a new price snapshot (or TREND_TTL passes, as
    the 24-hour change slides with the clock). The markets list would otherwise read every snapshot ever taken."""
    market_ids = list(market_ids)
    if not market_ids:
        return {}
    newest = dict(db.execute(f"SELECT market_id, MAX(id) FROM price_history WHERE market_id IN "
                             f"({','.join('?' * len(market_ids))}) GROUP BY market_id", market_ids).fetchall())
    out, stale, now = {}, [], time.time()
    with _trend_lock:
        for mid in market_ids:
            if mid not in newest:
                continue
            hit = _trend_cache.get((DB_PATH, mid, points))
            if hit and hit[0] == newest[mid] and now - hit[1] < TREND_TTL:
                out[mid] = hit[2]
            else:
                stale.append(mid)
    if stale:
        fresh = _price_trends(db, stale, points)
        with _trend_lock:
            if len(_trend_cache) > 5000:
                _trend_cache.clear()
            for mid, trend in fresh.items():
                _trend_cache[(DB_PATH, mid, points)] = (newest[mid], now, trend)
        out.update(fresh)
    return out


def _price_trends(db, market_ids, points=32):
    """Per market id: `spark`, a downsampled list of price snapshots (each a list with one price per outcome) for
    sparklines, and `delta`, each outcome's change since the last snapshot at least 24 hours old (or since the
    first snapshot when the market is younger than that). Times are school wall-clock strings, like now_str().
    Only the snapshots actually used are JSON-decoded."""
    market_ids = list(market_ids)
    if not market_ids:
        return {}
    cutoff = (parse_dt(now_str()) - timedelta(hours=24)).strftime("%Y-%m-%d %H:%M:%S")
    series = {}
    for r in db.execute(f"SELECT market_id, prices, created_at FROM price_history WHERE market_id IN "
                        f"({','.join('?' * len(market_ids))}) ORDER BY id", market_ids):
        series.setdefault(r["market_id"], []).append((r["created_at"], r["prices"]))
    out = {}
    for mid, s in series.items():
        latest_raw = s[-1][1]
        base_raw = s[0][1]
        for t, p_raw in s:
            if t <= cutoff:
                base_raw = p_raw
            else:
                break
        if len(s) > points:  # keep the first and last snapshot, evenly spaced in between
            s = [s[round(i * (len(s) - 1) / (points - 1))] for i in range(points)]
        latest = json.loads(latest_raw)
        base = json.loads(base_raw)
        out[mid] = {"spark": [json.loads(p_raw) for _, p_raw in s], "delta": [a - b for a, b in zip(latest, base)]}
    return out


@app.template_global()
def spark_points(trend, i=0, w=120, h=32):
    """SVG polyline points for outcome i's sparkline in a w x h box (prices 0..1, padded so the stroke fits)."""
    if not trend or not trend["spark"]:
        return ""
    vals = [p[i] if i < len(p) else 0 for p in trend["spark"]]
    if len(vals) == 1:
        vals = vals * 2
    lo, hi = min(vals), max(vals)
    if hi - lo < 0.08:  # flat-ish lines stay flat-ish instead of being blown up to full height
        mid = (hi + lo) / 2
        lo, hi = mid - 0.04, mid + 0.04
    pad = 3
    n = len(vals) - 1
    return " ".join(f"{pad + k * (w - 2 * pad) / n:.1f},{pad + (hi - v) / (hi - lo) * (h - 2 * pad):.1f}"
                    for k, v in enumerate(vals))


def snapshot_prices(db, market_id, b):
    m = db.execute("SELECT ou_line, line_step FROM markets WHERE id = ?", (market_id,)).fetchone()
    if is_moving_line(m):
        db.execute("INSERT INTO price_history (market_id, prices, created_at) VALUES (?, ?, ?)",
                   (market_id, json.dumps([exact_line(m["ou_line"])]), now_str()))
        return
    outs = get_outcomes(db, market_id)
    ps = lmsr.prices([o["shares"] for o in outs], b)
    db.execute("INSERT INTO price_history (market_id, prices, created_at) VALUES (?, ?, ?)",
               (market_id, json.dumps([round(p, 5) for p in ps]), now_str()))


def open_book_values(db, user_id=None):
    """{user_id: {market_id: cash-out value}} for every unresolved market. Each value is what the user's
    whole holding in that market would sell for right now, so buying can't inflate it. With user_id, only that
    player is valued (fast, for their own pages); without it the result is cached like net_worths()."""
    if user_id is None:
        version = _book_version(db)
        with _net_worth_lock:
            hit = _net_worth_cache.get("books")
            if hit and hit[0] == version and time.time() - hit[1] < NET_WORTH_TTL:
                return {u: dict(v) for u, v in hit[2].items()}
        books = _open_book_values(db, None)
        with _net_worth_lock:
            _net_worth_cache["books"] = (version, time.time(), books)
        return {u: dict(v) for u, v in books.items()}
    return _open_book_values(db, user_id)


MARKET_BOOK_TTL = 300  # seconds; a safety net, as a market's entry is redone as soon as anything in it changes
_market_books = {}  # (DB_PATH, market_id) -> (version, time cached, {user_id: value})


def _open_book_values(db, user_id):
    open_rows = db.execute(
        "SELECT id, b, ou_line, line_step, line_min, line_max, line_anchor, line_pressure, closes_at FROM markets "
        "WHERE status = 'open'").fetchall()
    if not open_rows:
        return {}
    if user_id is not None:
        return _value_books(db, open_rows, user_id)
    # Everyone's values, market by market: a trade only changes its own market, so only markets whose trades,
    # shares, line or open bets changed since last time are valued again.
    trades_v = {r[0]: (r[1], r[2]) for r in db.execute(
        "SELECT market_id, MAX(id), COUNT(*) FROM trades WHERE market_id IN "
        "(SELECT id FROM markets WHERE status = 'open') GROUP BY market_id")}
    shares_v = {}
    for r in db.execute("SELECT o.market_id, GROUP_CONCAT(o.shares) FROM outcomes o JOIN markets m ON m.id = o.market_id "
                        "WHERE m.status = 'open' GROUP BY o.market_id"):
        shares_v[r[0]] = r[1]
    bets_v = {r[0]: (r[1], r[2]) for r in db.execute(
        "SELECT market_id, COUNT(*), ROUND(SUM(stake), 2) FROM line_bets WHERE status = 'open' GROUP BY market_id")}
    now, result, stale, versions = time.time(), {}, [], {}
    with _net_worth_lock:
        for m in open_rows:
            mid = m["id"]
            versions[mid] = (trades_v.get(mid), shares_v.get(mid), bets_v.get(mid), m["b"], m["ou_line"],
                             m["line_step"], m["line_min"], m["line_max"], m["line_anchor"], m["line_pressure"])
            hit = _market_books.get((DB_PATH, mid))
            if hit and hit[0] == versions[mid] and now - hit[1] < MARKET_BOOK_TTL:
                for uid, value in hit[2].items():
                    result.setdefault(uid, {})[mid] = value
            else:
                stale.append(m)
    if stale:
        fresh = _value_books(db, stale, None)
        per_market = {m["id"]: {} for m in stale}
        for uid, values in fresh.items():
            for mid, value in values.items():
                per_market[mid][uid] = value
                result.setdefault(uid, {})[mid] = value
        with _net_worth_lock:
            if len(_market_books) > 5000:
                _market_books.clear()
            for mid, values in per_market.items():
                _market_books[(DB_PATH, mid)] = (versions[mid], now, values)
    return result


def _value_books(db, open_rows, user_id):
    """open_book_values() for the markets in open_rows (all open), for one player or (user_id None) everyone."""
    mine, args = ("", ()) if user_id is None else (" AND p.user_id = ?", (user_id,))
    ml_markets = {m["id"]: m for m in open_rows if is_moving_line(m)}
    lmsr_rows = [m for m in open_rows if not is_moving_line(m)]
    result = {}
    if lmsr_rows:
        outs_by_mid = {m["id"]: [] for m in lmsr_rows}
        mids = list(outs_by_mid.keys())
        ph = ",".join("?" * len(mids))
        for o in db.execute(f"SELECT id, market_id, shares FROM outcomes WHERE market_id IN ({ph}) ORDER BY market_id, position", mids):
            outs_by_mid[o["market_id"]].append(o)
        markets = {}
        for m in lmsr_rows:
            outs = outs_by_mid[m["id"]]
            markets[m["id"]] = (m["b"], [o["shares"] for o in outs], {o["id"]: i for i, o in enumerate(outs)})
        holdings = {}  # (user_id, market_id) -> effective share vector (for_j + sum_{k!=j} against_k)
        for uid, outcome_id, side, shares, mid in db.execute(
                f"SELECT p.user_id, p.outcome_id, p.side, p.shares, o.market_id FROM positions p "
                f"JOIN outcomes o ON o.id = p.outcome_id WHERE p.shares > 0 AND o.market_id IN ({ph})" + mine,
                mids + list(args)).fetchall():
            b, q, index = markets[mid]
            vec = holdings.get((uid, mid))
            if vec is None:
                vec = holdings[(uid, mid)] = [0.0] * len(q)
            pos_idx = index[outcome_id]
            if side == "against":
                for k in range(len(q)):
                    if k != pos_idx:
                        vec[k] += shares
            else:
                vec[pos_idx] += shares
        base_cost = {mid: lmsr.cost(q, b) for mid, (b, q, _) in markets.items()}  # the same for every holder
        for (uid, mid), h in holdings.items():
            b, q, _ = markets[mid]
            result.setdefault(uid, {})[mid] = base_cost[mid] - lmsr.cost([x - y for x, y in zip(q, h)], b)
    if ml_markets:
        mids = list(ml_markets.keys())
        ph = ",".join("?" * len(mids))
        groups = {}
        for bet in db.execute(f"SELECT user_id, market_id, side, stake, locked_line FROM line_bets "
                              f"WHERE status = 'open' AND market_id IN ({ph})" + mine.replace("p.", ""),
                              mids + list(args)):
            groups.setdefault((bet["user_id"], bet["market_id"]), []).append(bet)
        for (uid, mid), bets in groups.items():
            result.setdefault(uid, {})[mid] = liquidate_line_bets(ml_markets[mid], bets)
    return result


NET_WORTH_TTL = 30  # seconds; the cache is also dropped as soon as any trade, balance or loan changes
_net_worth_cache = {}
_net_worth_lock = threading.Lock()


def _book_version(db):
    """A few cheap aggregates that change whenever any trade, balance, loan or open bet does."""
    return (DB_PATH,) + tuple(db.execute(
        "SELECT (SELECT MAX(id) FROM trades), (SELECT MAX(id) FROM activity), "
        "(SELECT COUNT(*) FROM users), (SELECT ROUND(SUM(balance), 2) FROM users), "
        "(SELECT COUNT(*) FROM loans), (SELECT ROUND(SUM(owed + principal), 2) FROM loans "
        "WHERE status IN ('offered', 'active')), (SELECT COUNT(*) FROM markets WHERE status = 'open'), "
        "(SELECT COUNT(*) FROM lottery_tickets WHERE status = 'open'), "
        "(SELECT COUNT(*) FROM line_bets WHERE status = 'open'), "
        "(SELECT COUNT(*) FROM casino_games WHERE status = 'open')").fetchone())


def net_worths(db):
    """Every player's net worth. Valuing every open bet is the slowest thing the site does, so the result is reused
    until something that affects it changes (checked with a few cheap aggregates) or NET_WORTH_TTL passes."""
    version = _book_version(db)
    with _net_worth_lock:
        hit = _net_worth_cache.get("v")
        if hit and hit[0] == version and time.time() - hit[1] < NET_WORTH_TTL:
            return dict(hit[2])
    worth = _compute_net_worths(db)
    with _net_worth_lock:
        _net_worth_cache["v"] = (version, time.time(), worth)
    return dict(worth)


def _compute_net_worths(db):
    worth = {u["id"]: u["balance"] for u in db.execute("SELECT id, balance FROM users")}
    for uid, per_market in open_book_values(db).items():
        if uid in worth:  # (a cached value can outlive a deleted account by a moment)
            worth[uid] += sum(per_market.values())
    # loans: money held in an offer is still the lender's; on a running loan the lender is owed what the
    # borrower owes
    for l in db.execute("SELECT lender_id, borrower_id, principal, owed, status FROM loans "
                        "WHERE status IN ('offered', 'active')"):
        if l["status"] == "offered":
            worth[l["lender_id"]] = worth.get(l["lender_id"], 0) + l["principal"]
        else:
            worth[l["lender_id"]] = worth.get(l["lender_id"], 0) + l["owed"]
            worth[l["borrower_id"]] = worth.get(l["borrower_id"], 0) - l["owed"]
    # open (un-evaluated) lottery tickets count as Ⓜ50 each in net worth / leaderboard
    for r in db.execute("SELECT user_id, SUM(price) AS paid FROM lottery_tickets WHERE status = 'open' GROUP BY user_id"):
        worth[r["user_id"]] = worth.get(r["user_id"], 0) + lottery_sellback(r["paid"])
    # a blackjack hand being played counts at what was bet on it
    for r in db.execute("SELECT user_id, SUM(bet) AS bet FROM casino_games WHERE status = 'open' GROUP BY user_id"):
        worth[r["user_id"]] = worth.get(r["user_id"], 0) + r["bet"]
    return worth


class TradeError(Exception):
    pass


def log_activity(db, user_id, kind, amount, market=None, detail=""):
    """Record a balance change in the activity log. Call it right after the balance UPDATE, inside the same
    transaction, so balance_after is exact."""
    row = db.execute("SELECT balance FROM users WHERE id = ?", (user_id,)).fetchone()
    db.execute("INSERT INTO activity (user_id, kind, amount, balance_after, market_id, market_title, detail, created_at) "
               "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
               (user_id, kind, round(amount, 2), row["balance"] if row else None,
                market["id"] if market else None, market["question"] if market else "", detail, now_str()))


def entry_fee_due(db, m, user_id):
    """What this user owes the creator before their next bet in market m: ENTRY_FEE on their first bet, else 0.
    Nothing is owed on markets without a creator, by the creator, or by anyone who traded before fees existed."""
    if m["created_by"] is None:  # the weekly jackpot market has no creator: its entry fee goes to the lottery pot
        if not is_lottery_market(db, m):
            return 0.0
    elif user_id == m["created_by"]:
        return 0.0
    if db.execute("SELECT 1 FROM market_entries WHERE market_id = ? AND user_id = ?", (m["id"], user_id)).fetchone():
        return 0.0
    if db.execute("SELECT 1 FROM trades WHERE market_id = ? AND user_id = ? LIMIT 1", (m["id"], user_id)).fetchone():
        return 0.0
    return ENTRY_FEE


def is_lottery_market(db, m):
    """Is this the auto-created weekly 'Will the lottery jackpot be won?' market?"""
    return m["created_by"] is None and db.execute(
        "SELECT 1 FROM lottery_draws WHERE market_id = ? LIMIT 1", (m["id"],)).fetchone() is not None


def fee_payee_name(db, m):
    """Who a market's entry fee goes to, for messages: its creator, or the lottery pot."""
    return creator_name(db, m) or "the weekly lottery pot"


def pay_entry_fee(db, m, user_id, username, fee):
    """Take a first-bet entry fee from user_id and pay it to the market's creator, or into the lottery pot for the
    weekly jackpot market (which has no creator). Must run inside the caller's transaction."""
    db.execute("UPDATE users SET balance = ROUND(balance - ?, 2) WHERE id = ?", (fee, user_id))
    log_activity(db, user_id, "fee", -fee, m, f"Entry fee (first bet), paid to {fee_payee_name(db, m)}")
    if m["created_by"] is None:
        add_to_lottery_pot(db, fee, "fee")
        return
    db.execute("UPDATE users SET balance = ROUND(balance + ?, 2) WHERE id = ?", (fee, m["created_by"]))
    log_activity(db, m["created_by"], "earning", fee, m, f"Entry fee from {username}")
    db.execute("INSERT INTO market_entries (market_id, user_id, creator_id, fee, created_at) VALUES (?, ?, ?, ?, ?)",
               (m["id"], user_id, m["created_by"], fee, now_str()))


def creator_name(db, m):
    if m["created_by"] is None:
        return None
    row = db.execute("SELECT username FROM users WHERE id = ?", (m["created_by"],)).fetchone()
    return row["username"] if row else None


def refund_entry_fees(db, market_id, user_id=None, reason="Entry fee refunded"):
    """Give entry fees back (all entrants, or one), taking them back from the creator. Must run inside a
    transaction. The creator's balance won't go below zero."""
    m = db.execute("SELECT * FROM markets WHERE id = ?", (market_id,)).fetchone()
    sql, args = "SELECT * FROM market_entries WHERE market_id = ? AND fee > 0", [market_id]
    if user_id is not None:
        sql += " AND user_id = ?"
        args.append(user_id)
    for e in db.execute(sql, args).fetchall():
        payer = db.execute("SELECT username FROM users WHERE id = ?", (e["user_id"],)).fetchone()["username"]
        db.execute("UPDATE users SET balance = ROUND(balance + ?, 2) WHERE id = ?", (e["fee"], e["user_id"]))
        log_activity(db, e["user_id"], "refund", e["fee"], m, reason)
        db.execute("UPDATE users SET balance = MAX(0, ROUND(balance - ?, 2)) WHERE id = ?", (e["fee"], e["creator_id"]))
        log_activity(db, e["creator_id"], "earning", -e["fee"], m, f"Entry fee returned to {payer}")
        db.execute("DELETE FROM market_entries WHERE market_id = ? AND user_id = ?", (market_id, e["user_id"]))


def leftover_bonus(db, user_id, market_id):
    """The user's share of a resolved market's leftover pot (0 if none)."""
    return db.execute("SELECT COALESCE(SUM(amount), 0) FROM activity WHERE user_id = ? AND market_id = ? "
                      "AND kind = 'payout' AND detail LIKE 'Bonus:%'", (user_id, market_id)).fetchone()[0]


def leftover_and_weights(db, market_id, outcome_id, extra=None):
    """If outcome_id wins: (leftover, {user_id: unhedged winning shares}).

    `extra` = (user_key, bought_outcome_id, shares, money) adds a hypothetical buy on top of the real positions,
    used to preview the bonus a bet would get. user_key can be a user id or any placeholder for a visitor.

    leftover = the pot (money traders put in minus what they took out selling) minus Ⓜ1 per winning share,
    rounded to the cent. It's shared by *unhedged* winning shares: your winning shares minus the shares you hold
    on every outcome at once. A full set of outcomes always costs exactly Ⓜ1 and always pays exactly Ⓜ1, so it
    carries no risk and earns no bonus; otherwise anyone could buy big equal sets and take the leftover from
    the people who actually bet on an outcome."""
    pot = db.execute("SELECT COALESCE(SUM(amount), 0) FROM trades WHERE market_id = ?", (market_id,)).fetchone()[0]
    outcome_ids = [o["id"] for o in get_outcomes(db, market_id)]
    held = {}
    for p in db.execute("SELECT p.user_id, p.outcome_id, p.side, p.shares FROM positions p JOIN outcomes o "
                        "ON o.id = p.outcome_id WHERE o.market_id = ?", (market_id,)):
        mine = held.setdefault(p["user_id"], {})
        if p["side"] == "against":
            for oid in outcome_ids:
                if oid != p["outcome_id"]:
                    mine[oid] = mine.get(oid, 0.0) + p["shares"]
        else:
            mine[p["outcome_id"]] = mine.get(p["outcome_id"], 0.0) + p["shares"]
    if extra:
        who, bought, shares, money = extra
        mine = held.setdefault(who, {})
        mine[bought] = mine.get(bought, 0.0) + shares
        pot += money
    winning = sum(h.get(outcome_id, 0.0) for h in held.values())
    weights = {}
    for uid, h in held.items():
        hedged = min(h.get(oid, 0.0) for oid in outcome_ids)
        unhedged = h.get(outcome_id, 0.0) - hedged
        if unhedged > EPS:
            weights[uid] = unhedged
    return cents(pot - winning), weights


def estimated_bonus(db, market_id, outcome_id, user_id, extra=None):
    """If this outcome won right now, roughly what this user's share of the leftover pot would be. It's computed
    exactly like the real payout, but changes with every trade. Pass `extra` to include a bet not yet placed."""
    leftover, weights = leftover_and_weights(db, market_id, outcome_id, extra)
    total = sum(weights.values())
    if leftover < 0.01 or user_id not in weights:
        return 0.0
    return math.floor(leftover * weights[user_id] / total * 100) / 100


def trade_block_reason(db, user_id, market_id):
    """Why this user can't trade in this market, or None if they can."""
    if db.execute("SELECT 1 FROM trade_bans WHERE user_id = ?", (user_id,)).fetchone():
        return "An admin has turned off trading for your account."
    if db.execute("SELECT 1 FROM market_blocks WHERE user_id = ? AND market_id = ?",
                  (user_id, market_id)).fetchone():
        return "An admin has blocked you from betting on this market."
    return None


def refund_user_in_market(db, user_id, market_id, reason="Refund"):
    """Undo a user's bets in an unresolved market: give back what they net-spent, remove their shares
    from the market (reversing their effect on prices) and erase their trades. Must run inside a
    transaction. Returns the amount refunded."""
    m = db.execute("SELECT * FROM markets WHERE id = ?", (market_id,)).fetchone()
    if m is None or m["status"] != "open":
        return 0.0  # resolved/cancelled markets are already settled
    had_trades = db.execute("SELECT 1 FROM trades WHERE user_id = ? AND market_id = ? LIMIT 1",
                            (user_id, market_id)).fetchone()
    if not had_trades:
        return 0.0
    net = db.execute("SELECT COALESCE(SUM(amount), 0) FROM trades WHERE user_id = ? AND market_id = ?",
                     (user_id, market_id)).fetchone()[0]
    outs = get_outcomes(db, market_id)
    if is_moving_line(m):
        # Reverse line movement from this user's open line bets and remove them.
        open_bets = db.execute(
            "SELECT side, stake FROM line_bets WHERE user_id = ? AND market_id = ? AND status = 'open'",
            (user_id, market_id),
        ).fetchall()
        pressure = cents(line_pressure(m) - sum(float(r["stake"]) if r["side"] == "over" else -float(r["stake"])
                                                for r in open_bets))
        db.execute("UPDATE markets SET ou_line = ?, line_pressure = ? WHERE id = ?",
                   (line_for_pressure(m, pressure), pressure, market_id))
        db.execute("DELETE FROM line_bets WHERE user_id = ? AND market_id = ?", (user_id, market_id))
        db.execute("UPDATE limit_orders SET status = 'cancelled', updated_at = ? "
                   "WHERE user_id = ? AND market_id = ? AND status = 'open'", (now_str(), user_id, market_id))
    else:
        out_ids = [o["id"] for o in outs]
        for p in db.execute("SELECT p.outcome_id, p.side, p.shares FROM positions p JOIN outcomes o ON o.id = p.outcome_id "
                            "WHERE p.user_id = ? AND o.market_id = ?", (user_id, market_id)).fetchall():
            if p["side"] == "against":
                for oid in out_ids:
                    if oid != p["outcome_id"]:
                        db.execute("UPDATE outcomes SET shares = ROUND(shares - ?, 2) WHERE id = ?", (p["shares"], oid))
            else:
                db.execute("UPDATE outcomes SET shares = ROUND(shares - ?, 2) WHERE id = ?", (p["shares"], p["outcome_id"]))
        db.execute("DELETE FROM positions WHERE user_id = ? AND outcome_id IN "
                   "(SELECT id FROM outcomes WHERE market_id = ?)", (user_id, market_id))
    db.execute("DELETE FROM trades WHERE user_id = ? AND market_id = ?", (user_id, market_id))
    refund = cents(max(net, 0.0))  # if they already sold at a profit, there's nothing to give back
    if refund > 0:
        db.execute("UPDATE users SET balance = ROUND(balance + ?, 2) WHERE id = ?", (refund, user_id))
    log_activity(db, user_id, "refund", refund, m, f"{reason}: your bets here were removed")
    refund_entry_fees(db, market_id, user_id, f"{reason}: entry fee returned")
    snapshot_prices(db, market_id, m["b"])
    return refund


def cancel_trade(db, trade_id, reason="Refund"):
    """Undo one share purchase in an unresolved market: give the buyer back what they paid for it, take those
    shares out of their position and out of the market (reversing its effect on prices) and erase the trade.
    If it was their last trade here, their entry fee is returned too. Late-trading fees are not refunded.
    Raises TradeError when the purchase can't be undone. Returns (refund, trade row)."""
    db.execute("BEGIN IMMEDIATE")
    try:
        t = db.execute("SELECT t.*, o.label FROM trades t JOIN outcomes o ON o.id = t.outcome_id "
                       "WHERE t.id = ?", (trade_id,)).fetchone()
        if t is None:
            raise TradeError("That trade no longer exists.")
        m = db.execute("SELECT * FROM markets WHERE id = ?", (t["market_id"],)).fetchone()
        if m is None or m["status"] != "open":
            raise TradeError("Only trades in unresolved markets can be cancelled.")
        if t["shares"] <= 0 or t["via"]:
            raise TradeError("Only share purchases can be cancelled.")
        side = (t["side"] if "side" in t.keys() else None) or "for"
        pos = db.execute("SELECT * FROM positions WHERE user_id = ? AND outcome_id = ? AND side = ?",
                         (t["user_id"], t["outcome_id"], side)).fetchone()
        held = pos["shares"] if pos else 0.0
        if held < t["shares"] - 1e-6:
            raise TradeError(f"They've since sold some of these shares (they hold {held:,.2f} of "
                             f"{t['shares']:,.2f}). Refund all their bets in this market instead.")
        shares = min(t["shares"], held)
        refund = cents(max(t["amount"], 0.0))
        set_position(db, t["user_id"], t["outcome_id"], held - shares, max(pos["cost"] - refund, 0.0), side=side)
        outs = get_outcomes(db, m["id"])
        idx = [o["id"] for o in outs].index(t["outcome_id"])
        apply_outcome_delta(db, outs, idx, side, -lmsr.to_centi_shares(shares))
        db.execute("DELETE FROM trades WHERE id = ?", (trade_id,))
        if refund > 0:
            db.execute("UPDATE users SET balance = ROUND(balance + ?, 2) WHERE id = ?", (refund, t["user_id"]))
        log_activity(db, t["user_id"], "refund", refund, m,
                     f"{reason}: your purchase of {shares:,.2f} shares of “{side_label(t['label'], side)}” was cancelled")
        if not db.execute("SELECT 1 FROM trades WHERE user_id = ? AND market_id = ? LIMIT 1",
                          (t["user_id"], m["id"])).fetchone():
            refund_entry_fees(db, m["id"], t["user_id"], f"{reason}: entry fee returned")
        snapshot_prices(db, m["id"], m["b"])
        db.execute("COMMIT")
        return refund, t
    except Exception:
        db.execute("ROLLBACK")
        raise


def block_user_in_market(db, user_id, market_id):
    db.execute("BEGIN IMMEDIATE")
    try:
        db.execute("INSERT OR IGNORE INTO market_blocks (market_id, user_id, created_at) VALUES (?, ?, ?)",
                   (market_id, user_id, now_str()))
        refund = refund_user_in_market(db, user_id, market_id, "Refund (blocked from this market)")
        db.execute("COMMIT")
        return refund
    except Exception:
        db.execute("ROLLBACK")
        raise


def ban_user_from_trading(db, user_id):
    """Site-wide trading ban; refunds the user's bets in every unresolved market."""
    db.execute("BEGIN IMMEDIATE")
    try:
        db.execute("INSERT OR IGNORE INTO trade_bans (user_id, created_at) VALUES (?, ?)", (user_id, now_str()))
        refund = 0.0
        for r in db.execute("SELECT DISTINCT market_id FROM trades WHERE user_id = ?", (user_id,)).fetchall():
            refund += refund_user_in_market(db, user_id, r["market_id"], "Refund (trading turned off)")
        db.execute("COMMIT")
        return refund
    except Exception:
        db.execute("ROLLBACK")
        raise


def late_multiplier(m, now=None):
    """T in the late-trading fee for the time left before betting closes (see LATE_FEE_TIERS); 0 if none applies."""
    left = parse_dt(m["closes_at"]) - (now or datetime.now())
    for limit, t in LATE_FEE_TIERS:
        if left < limit:
            return t
    return 0.0


def late_fee(shares, avg_price, t, buy=True):
    """F = LATE_FEE_RATE x C x P(1 - P) x T, rounded to the cent. Buys pay at least LATE_SNIPE_RATE x C x P^2 x T,
    so near-certain outcomes can't be bought cheaply at the last minute; sells (cashing out) don't."""
    if t <= 0 or shares <= 0:
        return 0.0
    p = min(max(avg_price, 0.0), 1.0)
    fee = LATE_FEE_RATE * shares * p * (1 - p) * t
    if buy:
        fee = max(fee, LATE_SNIPE_RATE * shares * p * p * t)
    return cents(fee)


VALID_SIDES = ("for", "against")


def normalize_side(raw):
    s = (raw or "for").strip().lower()
    return s if s in VALID_SIDES else None


def opposite_side(side):
    return "against" if side == "for" else "for"


def is_multi_market(m, outs):
    return not (is_binary([o["label"] for o in outs]) or m["ou_line"] is not None)


def side_label(label, side):
    return f"Against {label}" if side == "against" else label


def q_after_delta(q_centi, idx, side, delta_centi):
    if side == "against":
        return [v + delta_centi if k != idx else v for k, v in enumerate(q_centi)]
    out = list(q_centi)
    out[idx] += delta_centi
    return out


def apply_outcome_delta(db, outs, idx, side, delta_centi):
    """Apply a centi-share delta to outcomes in the DB (one outcome for 'for', all other outcomes for 'against')."""
    if side == "against":
        for k, o in enumerate(outs):
            if k != idx:
                db.execute("UPDATE outcomes SET shares = ? WHERE id = ?",
                           (lmsr.from_centi_shares(lmsr.to_centi_shares(o["shares"]) + delta_centi), o["id"]))
    else:
        o = outs[idx]
        db.execute("UPDATE outcomes SET shares = ? WHERE id = ?",
                   (lmsr.from_centi_shares(lmsr.to_centi_shares(o["shares"]) + delta_centi), o["id"]))


def check_trade(m, outs, idx, action, value, balance=None, held=None, fee=0.0, side="for"):
    """Validate a single-leg trade and price it. Returns (shares, coins, late): shares bought/sold, coins spent/received
    before fees, and the late-trading fee. Raises TradeError with a user-facing message. balance/held may be None
    to skip those checks (used for logged-out quotes). `fee` is the entry fee owed on this buy, if any.

    Priced in whole cents and hundredths of a share, rounding against the trader (bought shares floored, buy cost
    rounded up, sale proceeds floored) so buying and selling back can never mint coins."""
    # Huge amounts (1e308) overflow to infinity once scaled to cents and can't be priced; nobody holds that much.
    if side not in VALID_SIDES:
        raise TradeError("Unknown side.")
    if side == "against" and not is_multi_market(m, outs):
        raise TradeError("Betting against an outcome is only available on multiple-choice markets.")
    if not math.isfinite(value) or value > MAX_TRADE_VALUE:
        raise TradeError(f"Enter an amount up to {MAX_TRADE_VALUE:,.0f}.")
    q_centi = [lmsr.to_centi_shares(o["shares"]) for o in outs]
    label = side_label(outs[idx]["label"], side)
    t = late_multiplier(m)
    if action == "buy":
        spend_cents = lmsr.to_cents(value)
        if spend_cents < lmsr.to_cents(MIN_BET):
            raise TradeError(f"Minimum bet is Ⓜ{MIN_BET:.0f}.")
        try:
            quote_fn = lmsr.quote_buy_against_cents if side == "against" else lmsr.quote_buy_cents
            shares_centi, cost_cents = quote_fn(q_centi, m["b"], idx, spend_cents)
        except ValueError as e:
            raise TradeError(str(e))
        shares = lmsr.from_centi_shares(shares_centi)
        amount = lmsr.from_cents(cost_cents)
        late = late_fee(shares, amount / shares, t)
        if balance is not None and cost_cents + lmsr.to_cents(fee) + lmsr.to_cents(late) > lmsr.to_cents(balance):
            extras = [f"Ⓜ{amount:,.2f} bet"]
            if fee:
                extras.append(f"Ⓜ{fee:,.0f} entry fee")
            if late:
                extras.append(f"Ⓜ{late:,.2f} late trading fee")
            if len(extras) > 1:
                raise TradeError(f"You need Ⓜ{amount + fee + late:,.2f} ({' + '.join(extras)}) "
                                 f"but have Ⓜ{balance:,.2f}.")
            raise TradeError(f"You don't have enough for that bet. Your balance is Ⓜ{balance:,.2f}.")
        return shares, amount, late
    if action == "sell":
        shares = value
        if held is not None and abs(shares - held) < 1e-6:
            shares = held
        sell_centi = lmsr.to_centi_shares(shares)
        if sell_centi <= 0:
            raise TradeError("Enter a number of shares to sell.")
        if held is not None and sell_centi > lmsr.to_centi_shares(held):
            raise TradeError(f"You only own {held:.2f} shares of “{label}”.")
        avail_centi = (min(q_centi[k] for k in range(len(q_centi)) if k != idx)
                       if side == "against" else q_centi[idx])
        if sell_centi > avail_centi:
            raise TradeError("Cannot sell more shares than are outstanding in the market.")
        quote_fn = lmsr.quote_sell_against_cents if side == "against" else lmsr.quote_sell_cents
        proceeds_cents = quote_fn(q_centi, m["b"], idx, sell_centi)
        if proceeds_cents < 1:
            raise TradeError("That's worth less than Ⓜ0.01. Sell more shares at once.")
        shares = lmsr.from_centi_shares(sell_centi)
        coins = lmsr.from_cents(proceeds_cents)
        return shares, coins, min(late_fee(shares, coins / shares, t, buy=False), coins)
    raise TradeError("Unknown action.")


def plan_trade(m, outs, idx, action, value, side="for", balance=None, held=None, opp_held=0.0, fee=0.0):
    """Validate and price a trade, including automatic sell-opposite-first unwinding on buys in multiple-choice markets.
    Returns a dict with keys: sell_leg (or None), buy_leg (or None), q_centi (after all legs), new_price (for `side`)."""
    if side not in VALID_SIDES:
        raise TradeError("Unknown side.")
    if side == "against" and not is_multi_market(m, outs):
        raise TradeError("Betting against an outcome is only available on multiple-choice markets.")
    if not math.isfinite(value) or value > MAX_TRADE_VALUE:
        raise TradeError(f"Enter an amount up to {MAX_TRADE_VALUE:,.0f}.")
    q_centi = [lmsr.to_centi_shares(o["shares"]) for o in outs]
    t = late_multiplier(m)

    if action == "sell":
        shares, coins, late = check_trade(m, outs, idx, "sell", value, balance, held, 0.0, side=side)
        sc = lmsr.to_centi_shares(shares)
        new_q = q_after_delta(q_centi, idx, side, -sc)
        p = lmsr.prices([x / lmsr.SHARES_SCALE for x in new_q], m["b"])[idx]
        return {
            "sell_leg": {"side": side, "shares": shares, "shares_centi": sc, "coins": coins, "late": late},
            "buy_leg": None,
            "q_centi": new_q,
            "new_price": (1.0 - p) if side == "against" else p,
        }

    if action != "buy":
        raise TradeError("Unknown action.")

    spend_cents = lmsr.to_cents(value)
    if spend_cents < lmsr.to_cents(MIN_BET):
        raise TradeError(f"Minimum bet is Ⓜ{MIN_BET:.0f}.")

    sell_leg = None
    remaining_cents = spend_cents
    avail_bal_cents = lmsr.to_cents(balance) if balance is not None else None
    opp_centi = lmsr.to_centi_shares(opp_held or 0.0)
    if is_multi_market(m, outs) and opp_centi > 0:
        opp_side = opposite_side(side)
        sell_sc, sell_coins_c = lmsr.sell_shares_for_proceeds_centi(
            q_centi, m["b"], idx, opp_centi, spend_cents, against=(opp_side == "against")
        )
        if sell_sc > 0 and sell_coins_c >= 1:
            sell_shares = lmsr.from_centi_shares(sell_sc)
            sell_coins = lmsr.from_cents(sell_coins_c)
            sell_late = min(late_fee(sell_shares, sell_coins / sell_shares, t, buy=False), sell_coins)
            sell_leg = {"side": opp_side, "shares": sell_shares, "shares_centi": sell_sc,
                        "coins": sell_coins, "late": sell_late}
            q_centi = q_after_delta(q_centi, idx, opp_side, -sell_sc)
            remaining_cents = max(0, spend_cents - sell_coins_c)
            if avail_bal_cents is not None:
                avail_bal_cents += sell_coins_c - lmsr.to_cents(sell_late)

    buy_leg = None
    if remaining_cents > 0:
        quote_fn = lmsr.quote_buy_against_cents if side == "against" else lmsr.quote_buy_cents
        try:
            buy_sc, buy_cost_c = quote_fn(q_centi, m["b"], idx, remaining_cents)
        except ValueError as e:
            if sell_leg is None:
                raise TradeError(str(e))
            buy_sc = buy_cost_c = 0
        if buy_sc > 0 and buy_cost_c > 0:
            buy_shares = lmsr.from_centi_shares(buy_sc)
            buy_coins = lmsr.from_cents(buy_cost_c)
            buy_late = late_fee(buy_shares, buy_coins / buy_shares, t, buy=True)
            eff_fee = fee if sell_leg is None else 0.0
            if avail_bal_cents is not None and buy_cost_c + lmsr.to_cents(eff_fee) + lmsr.to_cents(buy_late) > avail_bal_cents:
                avail_coins = lmsr.from_cents(avail_bal_cents)
                extras = [f"Ⓜ{buy_coins:,.2f} bet"]
                if eff_fee:
                    extras.append(f"Ⓜ{eff_fee:,.0f} entry fee")
                if buy_late:
                    extras.append(f"Ⓜ{buy_late:,.2f} late trading fee")
                if len(extras) > 1:
                    raise TradeError(f"You need Ⓜ{buy_coins + eff_fee + buy_late:,.2f} ({' + '.join(extras)}) "
                                     f"but have Ⓜ{avail_coins:,.2f}.")
                raise TradeError(f"You don't have enough for that bet. Your balance is Ⓜ{avail_coins:,.2f}.")
            buy_leg = {"side": side, "shares": buy_shares, "shares_centi": buy_sc,
                       "coins": buy_coins, "late": buy_late, "fee": eff_fee}
            q_centi = q_after_delta(q_centi, idx, side, buy_sc)

    if sell_leg is None and buy_leg is None:
        raise TradeError("Spend amount is too small to purchase shares.")

    p = lmsr.prices([x / lmsr.SHARES_SCALE for x in q_centi], m["b"])[idx]
    return {
        "sell_leg": sell_leg,
        "buy_leg": buy_leg,
        "q_centi": q_centi,
        "new_price": (1.0 - p) if side == "against" else p,
    }


def set_position(db, user_id, outcome_id, shares, cost, side="for"):
    """Store a user's holding of one outcome/side (removing it when nothing is left). Call inside a transaction."""
    if lmsr.to_centi_shares(shares) <= 0:
        db.execute("DELETE FROM positions WHERE user_id = ? AND outcome_id = ? AND side = ?",
                   (user_id, outcome_id, side))
    else:
        db.execute("INSERT INTO positions (user_id, outcome_id, side, shares, cost) VALUES (?, ?, ?, ?, ?) "
                   "ON CONFLICT(user_id, outcome_id, side) DO UPDATE SET shares = excluded.shares, cost = excluded.cost",
                   (user_id, outcome_id, side, lmsr.from_centi_shares(lmsr.to_centi_shares(shares)), cents(cost)))


def execute_trade(db, user_id, market_id, outcome_id, action, value, min_out=None, side="for"):
    """Buy (value = coins to spend) or sell (value = shares to sell) on `side` ('for' or 'against').
    On buys in multiple-choice markets, any held shares on the opposite side of the same outcome are sold first
    up to the spend amount before opening shares on `side`. Returns a status message."""
    if side not in VALID_SIDES:
        raise TradeError("Unknown side.")
    db.execute("BEGIN IMMEDIATE")
    try:
        m = db.execute("SELECT * FROM markets WHERE id = ?", (market_id,)).fetchone()
        if m is None:
            raise TradeError("Market not found.")
        if market_state(m) != "open":
            raise TradeError("This market is no longer accepting bets.")
        block = trade_block_reason(db, user_id, market_id)
        if block:
            raise TradeError(block)
        block = overdue_block(db, user_id) if action == "buy" else None
        if block:
            raise TradeError(block)
        outs = get_outcomes(db, market_id)
        ids = [o["id"] for o in outs]
        if outcome_id not in ids:
            raise TradeError("Unknown outcome.")
        idx = ids.index(outcome_id)
        raw_label = outs[idx]["label"]
        user = db.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
        pos = db.execute("SELECT * FROM positions WHERE user_id = ? AND outcome_id = ? AND side = ?",
                         (user_id, outcome_id, side)).fetchone()
        held = pos["shares"] if pos else 0.0
        held_cost = pos["cost"] if pos else 0.0
        opp_s = opposite_side(side)
        opp_pos = db.execute("SELECT * FROM positions WHERE user_id = ? AND outcome_id = ? AND side = ?",
                             (user_id, outcome_id, opp_s)).fetchone()
        opp_held = opp_pos["shares"] if opp_pos else 0.0
        opp_cost = opp_pos["cost"] if opp_pos else 0.0

        fee = entry_fee_due(db, m, user_id) if action == "buy" else 0.0
        plan = plan_trade(m, outs, idx, action, value, side=side, balance=user["balance"],
                          held=held, opp_held=opp_held, fee=fee)
        sell_leg, buy_leg = plan["sell_leg"], plan["buy_leg"]
        if min_out is not None:
            actual_out = buy_leg["shares"] if buy_leg else sell_leg["coins"]
            if actual_out < min_out - 1e-9:
                raise TradeError("The price moved since your quote. Check the new quote and try again.")

        now = now_str()
        t_mult = late_multiplier(m)
        payee = m["created_by"] if m["created_by"] not in (None, user_id) else None
        payee_name = creator_name(db, m) if payee else None
        parts = []
        total_late = 0.0

        if sell_leg:
            s_side = sell_leg["side"]
            s_shares, s_sc, s_coins, s_late = sell_leg["shares"], sell_leg["shares_centi"], sell_leg["coins"], sell_leg["late"]
            s_label = side_label(raw_label, s_side)
            cur_held = held if s_side == side else opp_held
            cur_cost = held_cost if s_side == side else opp_cost
            new_s = lmsr.from_centi_shares(lmsr.to_centi_shares(cur_held) - s_sc)
            new_c = cur_cost * (new_s / cur_held) if cur_held > 0 else 0.0
            apply_outcome_delta(db, outs, idx, s_side, -s_sc)
            outs = get_outcomes(db, market_id)
            db.execute("UPDATE users SET balance = ROUND(balance + ?, 2) WHERE id = ?", (s_coins, user_id))
            log_activity(db, user_id, "sell", s_coins, m, f"Sold {s_shares:,.2f} shares of “{s_label}”")
            if s_late:
                total_late = cents(total_late + s_late)
                db.execute("UPDATE users SET balance = ROUND(balance - ?, 2) WHERE id = ?", (s_late, user_id))
                log_activity(db, user_id, "fee", -s_late, m,
                             f"Late trading fee (×{fmt_number(t_mult)}, {s_shares:,.2f} shares at {s_coins / s_shares * 100:.0f}¢)"
                             + (f", paid to {payee_name}" if payee else ""))
                if payee:
                    db.execute("UPDATE users SET balance = ROUND(balance + ?, 2) WHERE id = ?", (s_late, payee))
                    log_activity(db, payee, "earning", s_late, m, f"Late trading fee from {user['username']}")
                else:
                    add_to_lottery_pot(db, s_late, "fee")
            set_position(db, user_id, outcome_id, new_s, new_c, side=s_side)
            db.execute("INSERT INTO trades (user_id, market_id, outcome_id, side, shares, amount, created_at) "
                       "VALUES (?, ?, ?, ?, ?, ?, ?)", (user_id, market_id, outcome_id, s_side, -s_shares, -s_coins, now))
            if action == "buy":
                parts.append(f"Sold {s_shares:,.2f} shares of “{s_label}” for Ⓜ{s_coins:,.2f}")
            else:
                parts.append(f"You received Ⓜ{s_coins:,.2f} for {s_shares:,.2f} shares of “{s_label}”")

        if buy_leg:
            b_side = buy_leg["side"]
            b_shares, b_sc, b_coins, b_late, b_fee = (buy_leg["shares"], buy_leg["shares_centi"],
                                                      buy_leg["coins"], buy_leg["late"], buy_leg["fee"])
            b_label = side_label(raw_label, b_side)
            creator = creator_name(db, m)
            if b_fee:
                pay_entry_fee(db, m, user_id, user["username"], b_fee)
            new_s = lmsr.from_centi_shares(lmsr.to_centi_shares(held) + b_sc)
            new_c = lmsr.from_cents(lmsr.to_cents(held_cost) + lmsr.to_cents(b_coins))
            apply_outcome_delta(db, outs, idx, b_side, b_sc)
            db.execute("UPDATE users SET balance = ROUND(balance - ?, 2) WHERE id = ?", (b_coins, user_id))
            log_activity(db, user_id, "buy", -b_coins, m, f"Bought {b_shares:,.2f} shares of “{b_label}”")
            if b_late:
                total_late = cents(total_late + b_late)
                db.execute("UPDATE users SET balance = ROUND(balance - ?, 2) WHERE id = ?", (b_late, user_id))
                log_activity(db, user_id, "fee", -b_late, m,
                             f"Late trading fee (×{fmt_number(t_mult)}, {b_shares:,.2f} shares at {b_coins / b_shares * 100:.0f}¢)"
                             + (f", paid to {payee_name}" if payee else ""))
                if payee:
                    db.execute("UPDATE users SET balance = ROUND(balance + ?, 2) WHERE id = ?", (b_late, payee))
                    log_activity(db, payee, "earning", b_late, m, f"Late trading fee from {user['username']}")
                else:
                    add_to_lottery_pot(db, b_late, "fee")
            set_position(db, user_id, outcome_id, new_s, new_c, side=b_side)
            db.execute("INSERT INTO trades (user_id, market_id, outcome_id, side, shares, amount, created_at) "
                       "VALUES (?, ?, ?, ?, ?, ?, ?)", (user_id, market_id, outcome_id, b_side, b_shares, b_coins, now))
            win_text = f"If “{raw_label}” doesn't win" if b_side == "against" else "If it wins"
            if sell_leg:
                parts.append(f"bought {b_shares:,.2f} shares of “{b_label}” for Ⓜ{b_coins:,.2f} ({win_text.lower()} they pay Ⓜ{new_s:,.2f} in total)")
            else:
                parts.append(f"You paid Ⓜ{b_coins:,.2f} for {b_shares:,.2f} shares of “{b_label}”"
                             + (f" plus a Ⓜ{b_fee:,.0f} entry fee to {fee_payee_name(db, m)}" if b_fee else "")
                             + f". {win_text} they pay Ⓜ{new_s:,.2f} in total")

        now_pct = plan["new_price"] * 100
        price_word = "Against price" if side == "against" else "Price"
        msg = (" and ".join(parts) if (sell_leg and buy_leg) else parts[0]) + f". {price_word} now {now_pct:.0f}%."
        if total_late:
            msg += f" Late trading fee: Ⓜ{total_late:,.2f}" + (f" (paid to {payee_name})." if payee else ".")
        msg += f" Balance: Ⓜ{db.execute('SELECT balance FROM users WHERE id = ?', (user_id,)).fetchone()[0]:,.2f}."
        snapshot_prices(db, market_id, m["b"])
        process_limit_orders(db, market_id)
        db.execute("COMMIT")
    except Exception:
        db.execute("ROLLBACK")
        raise
    if action == "buy":
        try:
            if award_black_friday(db, user_id):
                msg += f" 🎉 Black Friday bonus: Ⓜ{BLACK_FRIDAY_BONUS:,.0f} added to your balance!"
            elif black_friday_active():
                u = db.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
                pr = black_friday_progress(db, u)
                if pr and pr["done"] and not pr["awarded"]:
                    msg += (f" 🎉 You've qualified for the Ⓜ{BLACK_FRIDAY_BONUS:,.0f} Black Friday bonus. It's paid "
                            "after midnight, as long as you haven't sold these bets back.")
        except Exception:  # a promo problem must never undo or hide a completed bet
            log.exception("Black Friday bonus check failed for user %s", user_id)
    return msg


# ---------------------------------------------------------------- Black Friday promotion
# On Black Friday (the day after the 4th Thursday of November, school time) players can earn a one-time
# BLACK_FRIDAY_BONUS:
#   - people who sign up that day: make a market, or bet at least PROMO_MIN_BET on one market;
#   - everyone who signed up before: make a market, or bet at least PROMO_MIN_BET on each of two different markets.
# The qualifying actions must happen on Black Friday. "Make a market" means one an admin made directly that day, or a
# proposal submitted that day once it's approved. That pays at once (checked after every buy, which covers market
# creation since every new market comes with the creator's bet), even if the approval is after Black Friday.
# Bets count by net spend (buys minus anything sold back, including sales after midnight) and are paid when Black
# Friday is over (settle_black_friday), so buying Ⓜ10 and selling it straight back doesn't earn anything.
PROMOS_ON = os.environ.get("MAMS_PROMOS", "1") != "0"
BLACK_FRIDAY_BONUS = 500.0
PROMO_MIN_BET = 10.0
PROMO_LATE_APPROVAL_DAYS = 30  # how long after Black Friday a proposal made that day can still earn the bonus
_bf_settled_year = None  # the last Black Friday whose bets were settled, so requests skip the check after that


def black_friday(year):
    wd = date(year, 11, 1).weekday()  # Monday = 0, Thursday = 3
    return date(year, 11, 1 + (3 - wd) % 7 + 22)


def black_friday_active(today=None):
    today = today or date.today()
    return PROMOS_ON and today == black_friday(today.year)


def black_friday_progress(db, user):
    """Where a user stands this year: None if they can't take part (signed up after Black Friday), else a dict
    with new (signed up that day), made (markets made), bets (markets with PROMO_MIN_BET bet), needed (bets
    needed), done and awarded."""
    bf = black_friday(date.today().year)
    start, end = f"{bf} 00:00:00", f"{bf + timedelta(days=1)} 00:00:00"
    if user["created_at"] >= end:
        return None
    made = db.execute(
        "SELECT (SELECT COUNT(*) FROM markets WHERE created_by = ? AND created_at >= ? AND created_at < ?) "
        "+ (SELECT COUNT(*) FROM proposals WHERE user_id = ? AND created_at >= ? AND created_at < ? "
        "AND market_id IS NOT NULL)", (user["id"], start, end, user["id"], start, end)).fetchone()[0]
    # net spend per market: buys made on Black Friday, minus sales from then on (amount is negative for a sale)
    bets = db.execute(
        "SELECT COUNT(*) FROM (SELECT market_id FROM trades WHERE user_id = ? AND created_at >= ? AND via IS NULL "
        "GROUP BY market_id HAVING SUM(CASE WHEN shares > 0 AND created_at < ? THEN amount WHEN shares < 0 "
        "THEN amount ELSE 0 END) >= ?)", (user["id"], start, end, PROMO_MIN_BET - EPS)).fetchone()[0]
    new = user["created_at"] >= start
    needed = 1 if new else 2
    awarded = db.execute("SELECT 1 FROM promo_awards WHERE user_id = ? AND promo = ?",
                         (user["id"], f"black_friday_{bf.year}")).fetchone() is not None
    return {"new": new, "made": made, "bets": bets, "needed": needed, "done": made >= 1 or bets >= needed,
            "awarded": awarded}


def award_black_friday(db, user_id, final=False):
    """Pay the Black Friday bonus if this user has earned it. Before settlement (`final` False) only making a market
    pays; qualifying bets wait for settle_black_friday. Returns the amount paid (0 if not)."""
    today = date.today()
    bf = black_friday(today.year)
    if not PROMOS_ON or not bf <= today <= bf + timedelta(days=PROMO_LATE_APPROVAL_DAYS):
        return 0.0
    user = db.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
    if user is None or user["held"]:
        return 0.0
    progress = black_friday_progress(db, user)
    if progress is None or progress["awarded"] or not (progress["done"] if final else progress["made"]):
        return 0.0
    db.execute("BEGIN IMMEDIATE")
    try:
        if db.execute("INSERT OR IGNORE INTO promo_awards (user_id, promo, amount, created_at) VALUES (?, ?, ?, ?)",
                      (user_id, f"black_friday_{bf.year}", BLACK_FRIDAY_BONUS, now_str())).rowcount:
            db.execute("UPDATE users SET balance = ROUND(balance + ?, 2) WHERE id = ?", (BLACK_FRIDAY_BONUS, user_id))
            log_activity(db, user_id, "bonus", BLACK_FRIDAY_BONUS, None, "Black Friday bonus")
            paid = BLACK_FRIDAY_BONUS
        else:
            paid = 0.0  # another request paid it a moment ago
        db.execute("COMMIT")
    except Exception:
        db.execute("ROLLBACK")
        raise
    if paid:
        log_event("promo_awarded", user_id=user_id, username=user["username"],
                  detail=f"Black Friday bonus Ⓜ{paid:,.0f}")
    return paid


def settle_black_friday(db):
    """Once Black Friday is over, pay everyone whose bets that day still qualify. Called on each request; does the
    work once (the first request after midnight) and is cheap after that."""
    global _bf_settled_year
    today = date.today()
    bf = black_friday(today.year)
    if not PROMOS_ON or _bf_settled_year == bf.year or not bf < today <= bf + timedelta(days=PROMO_LATE_APPROVAL_DAYS):
        return
    key = f"black_friday_{bf.year}_settled"
    if db.execute("SELECT 1 FROM site_settings WHERE key = ?", (key,)).fetchone() is None:
        start, end = f"{bf} 00:00:00", f"{bf + timedelta(days=1)} 00:00:00"
        for r in db.execute("SELECT DISTINCT user_id FROM trades WHERE created_at >= ? AND created_at < ?",
                            (start, end)).fetchall():
            try:
                award_black_friday(db, r["user_id"], final=True)
            except Exception:
                log.exception("Black Friday settlement failed for user %s", r["user_id"])
        db.execute("INSERT OR IGNORE INTO site_settings (key, value, updated_at) VALUES (?, ?, ?)",
                   (key, now_str(), now_str()))
    _bf_settled_year = bf.year


def _try_fill_limit_order(db, m, outs, idx, order):
    """Attempt to fill a triggered limit order up to its limit_price without putting the user into debt
    or exceeding held shares. Supports side='for' and side='against', and unwinds opposite-side shares
    first on buys in multiple-choice markets. Must be called inside an open transaction."""
    uid = order["user_id"]
    market_id = m["id"]
    outcome_id = order["outcome_id"]
    action = order["action"]
    side = (order["side"] if "side" in order.keys() else None) or "for"
    limit_price = float(order["limit_price"])

    if trade_block_reason(db, uid, market_id):
        return None
    if action == "buy" and overdue_block(db, uid):
        return None
    if side == "against" and not is_multi_market(m, outs):
        return None

    user = db.execute("SELECT * FROM users WHERE id = ?", (uid,)).fetchone()
    if user is None:
        return None
    pos = db.execute("SELECT * FROM positions WHERE user_id = ? AND outcome_id = ? AND side = ?",
                     (uid, outcome_id, side)).fetchone()
    held = pos["shares"] if pos else 0.0
    held_cost = pos["cost"] if pos else 0.0
    held_centi = lmsr.to_centi_shares(held)
    q_centi = [lmsr.to_centi_shares(o["shares"]) for o in outs]
    q = [x / lmsr.SHARES_SCALE for x in q_centi]
    t = late_multiplier(m)
    raw_label = outs[idx]["label"]
    label = side_label(raw_label, side)

    if action == "buy":
        rem_cents = lmsr.to_cents(order["remaining"])
        if rem_cents <= 0:
            return None
        max_sc_price = (lmsr.max_buy_against_shares_to_price_centi(q_centi, m["b"], idx, limit_price)
                        if side == "against"
                        else lmsr.max_buy_shares_to_price_centi(q_centi, m["b"], idx, limit_price))
        if max_sc_price <= 0:
            return None

        # Sell opposite-side shares first on buys in multiple-choice markets (up to limit_price and remaining budget).
        if is_multi_market(m, outs):
            opp_s = opposite_side(side)
            opp_pos = db.execute("SELECT * FROM positions WHERE user_id = ? AND outcome_id = ? AND side = ?",
                                 (uid, outcome_id, opp_s)).fetchone()
            opp_held = opp_pos["shares"] if opp_pos else 0.0
            opp_cost = opp_pos["cost"] if opp_pos else 0.0
            opp_centi = lmsr.to_centi_shares(opp_held)
            if opp_centi > 0:
                cap_sc = min(opp_centi, max_sc_price)
                sell_sc, sell_coins_c = lmsr.sell_shares_for_proceeds_centi(
                    q_centi, m["b"], idx, cap_sc, rem_cents, against=(opp_s == "against")
                )
                if sell_sc > 0 and sell_coins_c >= 1:
                    shares = lmsr.from_centi_shares(sell_sc)
                    coins = lmsr.from_cents(sell_coins_c)
                    late = min(late_fee(shares, coins / shares, t, buy=False), coins)
                    new_opp_shares = lmsr.from_centi_shares(opp_centi - sell_sc)
                    new_opp_cost = opp_cost * (new_opp_shares / opp_held) if opp_held > 0 else 0.0
                    opp_label = side_label(raw_label, opp_s)
                    now = now_str()
                    apply_outcome_delta(db, outs, idx, opp_s, -sell_sc)
                    db.execute("UPDATE users SET balance = ROUND(balance + ?, 2) WHERE id = ?", (coins, uid))
                    log_activity(db, uid, "sell", coins, m,
                                 f"Limit unwind: sold {shares:,.2f} shares of “{opp_label}” (limit {limit_price * 100:.0f}%)")
                    if late:
                        payee = m["created_by"] if m["created_by"] not in (None, uid) else None
                        payee_name = creator_name(db, m) if payee else None
                        db.execute("UPDATE users SET balance = ROUND(balance - ?, 2) WHERE id = ?", (late, uid))
                        log_activity(db, uid, "fee", -late, m,
                                     f"Late trading fee (×{fmt_number(t)}, {shares:,.2f} shares at {coins / shares * 100:.0f}¢)"
                                     + (f", paid to {payee_name}" if payee else ""))
                        if payee:
                            db.execute("UPDATE users SET balance = ROUND(balance + ?, 2) WHERE id = ?", (late, payee))
                            log_activity(db, payee, "earning", late, m, f"Late trading fee from {user['username']}")
                    set_position(db, uid, outcome_id, new_opp_shares, new_opp_cost, side=opp_s)
                    db.execute("INSERT INTO trades (user_id, market_id, outcome_id, side, shares, amount, created_at, via) "
                               "VALUES (?, ?, ?, ?, ?, ?, ?, 'limit')",
                               (uid, market_id, outcome_id, opp_s, -shares, -coins, now))
                    new_rem_cents = max(0, rem_cents - sell_coins_c)
                    new_rem = lmsr.from_cents(new_rem_cents)
                    new_status = "filled" if new_rem_cents <= 0 else "open"
                    db.execute("UPDATE limit_orders SET remaining = ?, status = ?, updated_at = ? WHERE id = ?",
                               (new_rem, new_status, now, order["id"]))
                    return {"order_id": order["id"], "user_id": uid, "action": "unwind", "side": opp_s,
                            "shares": shares, "coins": coins, "fee": 0.0, "late": late}

        fee = entry_fee_due(db, m, uid)
        fee_cents = lmsr.to_cents(fee)
        bal_cents = lmsr.to_cents(user["balance"])
        if bal_cents <= fee_cents:
            return None

        # Cap shares by remaining order budget (coins before fees) and by user's available cash (never debt).
        max_spend_cents = min(rem_cents, bal_cents - fee_cents)
        if max_spend_cents <= 0:
            return None
        try:
            quote_fn = lmsr.quote_buy_against_cents if side == "against" else lmsr.quote_buy_cents
            max_sc_spend, _ = quote_fn(q_centi, m["b"], idx, max_spend_cents)
        except ValueError:
            return None

        hi = min(max_sc_price, max_sc_spend)
        if hi <= 0:
            return None

        cost_fn = lmsr.cost_for_against_shares if side == "against" else lmsr.cost_for_shares

        def buy_total_cents(sc):
            cost_c = math.ceil(cost_fn(q, m["b"], idx, sc / lmsr.SHARES_SCALE) * lmsr.CENTS_PER_COIN)
            if cost_c <= 0:
                return 0, 0, 0
            sh = sc / lmsr.SHARES_SCALE
            amt = cost_c / lmsr.CENTS_PER_COIN
            late_c = lmsr.to_cents(late_fee(sh, amt / sh, t, buy=True))
            return cost_c, late_c, cost_c + fee_cents + late_c

        cost_cents, late_cents, total_cents = buy_total_cents(hi)
        if total_cents > bal_cents or cost_cents > rem_cents:
            lo, best = 1, 0
            while lo <= hi:
                mid_sc = (lo + hi) // 2
                c_c, l_c, tot_c = buy_total_cents(mid_sc)
                if tot_c <= bal_cents and c_c <= rem_cents:
                    best = mid_sc
                    lo = mid_sc + 1
                else:
                    hi = mid_sc - 1
            if best <= 0:
                return None
            shares_centi = best
            cost_cents, late_cents, _ = buy_total_cents(shares_centi)
        else:
            shares_centi = hi

        if shares_centi <= 0 or cost_cents <= 0:
            return None

        shares = lmsr.from_centi_shares(shares_centi)
        coins = lmsr.from_cents(cost_cents)
        late = lmsr.from_cents(late_cents)

        if fee:
            pay_entry_fee(db, m, uid, user["username"], fee)

        d_shares_centi, d_cash = shares_centi, -coins
        new_shares = lmsr.from_centi_shares(held_centi + shares_centi)
        new_cost = lmsr.from_cents(lmsr.to_cents(held_cost) + cost_cents)
        detail = f"Limit buy: {shares:,.2f} shares of “{label}” (limit {limit_price * 100:.0f}%)"
        new_rem_cents = max(0, rem_cents - cost_cents)
        new_rem = lmsr.from_cents(new_rem_cents)
        new_status = "filled" if new_rem_cents <= 0 else "open"

    else:  # sell
        rem_sc = lmsr.to_centi_shares(order["remaining"])
        if rem_sc <= 0 or held_centi <= 0:
            return None
        max_sc_price = (lmsr.max_sell_against_shares_to_price_centi(q_centi, m["b"], idx, limit_price)
                        if side == "against"
                        else lmsr.max_sell_shares_to_price_centi(q_centi, m["b"], idx, limit_price))
        if max_sc_price <= 0:
            return None
        avail_sc = (min(q_centi[k] for k in range(len(q_centi)) if k != idx)
                    if side == "against" else q_centi[idx])
        shares_centi = min(max_sc_price, rem_sc, held_centi, avail_sc)
        if shares_centi <= 0:
            return None
        quote_fn = lmsr.quote_sell_against_cents if side == "against" else lmsr.quote_sell_cents
        proceeds_cents = quote_fn(q_centi, m["b"], idx, shares_centi)
        if proceeds_cents < 1:
            return None
        shares = lmsr.from_centi_shares(shares_centi)
        coins = lmsr.from_cents(proceeds_cents)
        fee = 0.0
        late = min(late_fee(shares, coins / shares, t, buy=False), coins)

        d_shares_centi, d_cash = -shares_centi, coins
        new_shares = lmsr.from_centi_shares(held_centi - shares_centi)
        new_cost = held_cost * (new_shares / held) if held > 0 else 0.0
        detail = f"Limit sell: {shares:,.2f} shares of “{label}” (limit {limit_price * 100:.0f}%)"
        new_rem_sc = max(0, rem_sc - shares_centi)
        new_rem = lmsr.from_centi_shares(new_rem_sc)
        new_status = "filled" if new_rem_sc <= 0 else "open"

    now = now_str()
    d_shares = lmsr.from_centi_shares(d_shares_centi)
    apply_outcome_delta(db, outs, idx, side, d_shares_centi)
    db.execute("UPDATE users SET balance = ROUND(balance + ?, 2) WHERE id = ?", (d_cash, uid))
    log_activity(db, uid, action, d_cash, m, detail)
    if late:
        payee = m["created_by"] if m["created_by"] not in (None, uid) else None
        payee_name = creator_name(db, m) if payee else None
        db.execute("UPDATE users SET balance = ROUND(balance - ?, 2) WHERE id = ?", (late, uid))
        log_activity(db, uid, "fee", -late, m,
                     f"Late trading fee (×{fmt_number(t)}, {shares:,.2f} shares at {coins / shares * 100:.0f}¢)"
                     + (f", paid to {payee_name}" if payee else ""))
        if payee:
            db.execute("UPDATE users SET balance = ROUND(balance + ?, 2) WHERE id = ?", (late, payee))
            log_activity(db, payee, "earning", late, m, f"Late trading fee from {user['username']}")
        else:
            add_to_lottery_pot(db, late, "fee")
    set_position(db, uid, outcome_id, new_shares, new_cost, side=side)
    db.execute("INSERT INTO trades (user_id, market_id, outcome_id, side, shares, amount, created_at, via) "
               "VALUES (?, ?, ?, ?, ?, ?, ?, 'limit')",
               (uid, market_id, outcome_id, side, d_shares, -d_cash, now))
    db.execute("UPDATE limit_orders SET remaining = ?, status = ?, updated_at = ? WHERE id = ?",
               (new_rem, new_status, now, order["id"]))
    return {"order_id": order["id"], "user_id": uid, "action": action, "side": side,
            "shares": shares, "coins": coins, "fee": fee, "late": late}


def process_limit_orders(db, market_id, max_steps=100):
    """Fill any triggered open limit orders on `market_id` in price-time priority.
    Must be called inside an open DB transaction. Returns list of fill dicts."""
    m = db.execute("SELECT * FROM markets WHERE id = ?", (market_id,)).fetchone()
    if m is None or market_state(m) != "open":
        return []
    fills = []
    skipped = {}  # order_id -> (balance_cents, for_centi, against_centi, rounded_price)
    for _ in range(max_steps):
        outs = get_outcomes(db, market_id)
        if not outs:
            break
        id_to_idx = {o["id"]: i for i, o in enumerate(outs)}
        p_list = lmsr.prices([o["shares"] for o in outs], m["b"])
        orders = db.execute(
            "SELECT * FROM limit_orders WHERE market_id = ? AND status = 'open' ORDER BY id ASC",
            (market_id,),
        ).fetchall()
        candidates = []
        for o in orders:
            idx = id_to_idx.get(o["outcome_id"])
            if idx is None:
                continue
            side = (o["side"] if "side" in o.keys() else None) or "for"
            p = (1.0 - p_list[idx]) if side == "against" else p_list[idx]
            lp = float(o["limit_price"])
            if o["action"] == "buy" and p <= lp + 1e-12:
                candidates.append((-(lp - p), o["id"], idx, o, p))
            elif o["action"] == "sell" and p >= lp - 1e-12:
                candidates.append((-(p - lp), o["id"], idx, o, p))
        if not candidates:
            break
        candidates.sort(key=lambda item: (item[0], item[1]))
        filled_any = False
        for _, oid, idx, order, eff_p in candidates:
            u_row = db.execute("SELECT balance FROM users WHERE id = ?", (order["user_id"],)).fetchone()
            p_rows = {r["side"]: r["shares"] for r in db.execute(
                "SELECT side, shares FROM positions WHERE user_id = ? AND outcome_id = ?",
                (order["user_id"], order["outcome_id"]),
            ).fetchall()}
            state_key = (
                lmsr.to_cents(u_row["balance"]) if u_row else 0,
                lmsr.to_centi_shares(p_rows.get("for", 0.0)),
                lmsr.to_centi_shares(p_rows.get("against", 0.0)),
                round(eff_p, 8),
            )
            if skipped.get(oid) == state_key:
                continue
            res = _try_fill_limit_order(db, m, outs, idx, order)
            if res is not None:
                fills.append(res)
                skipped.pop(oid, None)
                filled_any = True
                break
            skipped[oid] = state_key
        if not filled_any:
            break
    if fills:
        snapshot_prices(db, market_id, m["b"])
    return fills


def place_limit_order(db, user_id, market_id, outcome_id, action, value, limit_price, side="for"):
    """Create a standing limit order (buy or sell, for or against) and immediately process it if marketable."""
    if action not in ("buy", "sell"):
        raise TradeError("Unknown action.")
    if side not in VALID_SIDES:
        raise TradeError("Unknown side.")
    if not math.isfinite(limit_price) or limit_price < 0.01 - 1e-9 or limit_price > 0.99 + 1e-9:
        raise TradeError("Limit price must be between 1% and 99%.")
    limit_price = round(min(max(limit_price, 0.01), 0.99), 4)
    if action == "buy":
        amount = lmsr.from_cents(lmsr.to_cents(value))
        if lmsr.to_cents(amount) < lmsr.to_cents(MIN_BET):
            raise TradeError(f"Minimum bet is Ⓜ{MIN_BET:.0f}.")
    else:
        amount = lmsr.from_centi_shares(lmsr.to_centi_shares(value))
        if lmsr.to_centi_shares(amount) <= 0:
            raise TradeError("Enter a number of shares to sell.")

    db.execute("BEGIN IMMEDIATE")
    try:
        m = db.execute("SELECT * FROM markets WHERE id = ?", (market_id,)).fetchone()
        if m is None:
            raise TradeError("Market not found.")
        if market_state(m) != "open":
            raise TradeError("This market is no longer accepting bets.")
        block = trade_block_reason(db, user_id, market_id)
        if block:
            raise TradeError(block)
        if action == "buy":
            block = overdue_block(db, user_id)
            if block:
                raise TradeError(block)
        outs = get_outcomes(db, market_id)
        if side == "against" and not is_multi_market(m, outs):
            raise TradeError("Betting against an outcome is only available on multiple-choice markets.")
        ids = [o["id"] for o in outs]
        if outcome_id not in ids:
            raise TradeError("Unknown outcome.")
        label = side_label(outs[ids.index(outcome_id)]["label"], side)
        now = now_str()
        cur = db.execute(
            "INSERT INTO limit_orders (user_id, market_id, outcome_id, side, action, limit_price, amount, remaining, "
            "status, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'open', ?, ?)",
            (user_id, market_id, outcome_id, side, action, limit_price, amount, amount, now, now),
        )
        oid = cur.lastrowid
        fills = process_limit_orders(db, market_id)
        order = db.execute("SELECT * FROM limit_orders WHERE id = ?", (oid,)).fetchone()
        db.execute("COMMIT")

        my_fills = [f for f in fills if f["order_id"] == oid]
        buy_fills = [f for f in my_fills if f["action"] != "unwind"]
        unwind_fills = [f for f in my_fills if f["action"] == "unwind"]
        filled_shares = sum(f["shares"] for f in buy_fills)
        filled_coins = sum(f["coins"] for f in buy_fills)
        unwind_shares = sum(f["shares"] for f in unwind_fills)
        unwind_coins = sum(f["coins"] for f in unwind_fills)
        pct_val = round(limit_price * 100, 1)
        pct_str = f"{pct_val:.0f}%" if pct_val == int(pct_val) else f"{pct_val:.1f}%"
        if order["status"] == "filled":
            if action == "buy":
                if unwind_fills and buy_fills:
                    return (f"Limit buy filled immediately: unwound {unwind_shares:,.2f} opposite shares for Ⓜ{unwind_coins:,.2f} "
                            f"and paid Ⓜ{filled_coins:,.2f} for {filled_shares:,.2f} shares of “{label}” (limit {pct_str}).")
                if unwind_fills:
                    return (f"Limit buy filled immediately by selling {unwind_shares:,.2f} opposite shares for Ⓜ{unwind_coins:,.2f} "
                            f"(limit {pct_str}).")
                return (f"Limit buy filled immediately: paid Ⓜ{filled_coins:,.2f} for {filled_shares:,.2f} shares "
                        f"of “{label}” (limit {pct_str}).")
            return (f"Limit sell filled immediately: sold {filled_shares:,.2f} shares of “{label}” "
                    f"for Ⓜ{filled_coins:,.2f} (limit {pct_str}).")
        if my_fills:
            if action == "buy":
                done_coins = unwind_coins + filled_coins
                return (f"Limit buy partially filled (Ⓜ{done_coins:,.2f} on “{label}”). "
                        f"Remaining Ⓜ{order['remaining']:,.2f} stays open at {pct_str} or lower.")
            return (f"Limit sell partially filled ({filled_shares:,.2f} shares of “{label}” for Ⓜ{filled_coins:,.2f}). "
                    f"Remaining {order['remaining']:,.2f} shares stay open at {pct_str} or higher.")
        if action == "buy":
            return (f"Limit buy placed: Ⓜ{amount:,.2f} of “{label}” at {pct_str} or lower. "
                    f"Your cash stays spendable until it triggers.")
        return f"Limit sell placed: {amount:,.2f} shares of “{label}” at {pct_str} or higher."
    except Exception:
        db.execute("ROLLBACK")
        raise


def cancel_limit_order(db, user_id, order_id):
    """Cancel a single open limit order owned by user_id. Returns True if cancelled."""
    now = now_str()
    cur = db.execute(
        "UPDATE limit_orders SET status = 'cancelled', updated_at = ? WHERE id = ? AND user_id = ? AND status = 'open'",
        (now, order_id, user_id),
    )
    db.commit()
    return cur.rowcount > 0


def cancel_all_limit_orders(db, user_id):
    """Cancel all open limit orders owned by user_id. Returns count cancelled."""
    now = now_str()
    cur = db.execute(
        "UPDATE limit_orders SET status = 'cancelled', updated_at = ? WHERE user_id = ? AND status = 'open'",
        (now, user_id),
    )
    db.commit()
    return cur.rowcount


def opposite_side_block(db, user_id, market_id, side):
    """Why this player can't bet `side` on a moving-line market: they hold an open bet on the other side. Bets lock
    the current line and then move it, so Over at 80 (line now 90) plus Under at 90 would win both bets anywhere in
    between and break even everywhere else, a bet that can't lose."""
    other = "under" if side == "over" else "over"
    if db.execute("SELECT 1 FROM line_bets WHERE user_id = ? AND market_id = ? AND side = ? AND status = 'open' LIMIT 1",
                  (user_id, market_id, other)).fetchone():
        return (f"You have an open {other.title()} bet on this market. Cash it out before betting {side.title()}: "
                "holding both sides at different lines would be a bet that can't lose.")
    return None


def _apply_line_bet(db, m, outs, user, side, stake, via=""):
    """Execute one 50/50 Moving-Line bet inside an open DB transaction. Returns dict with bet_id and quote fields."""
    uid = user["id"]
    market_id = m["id"]
    fee = entry_fee_due(db, m, uid)
    q = quote_moving_line_bet(m, side, stake, balance=user["balance"], fee=fee)
    if fee:
        pay_entry_fee(db, m, uid, user["username"], fee)
    now = now_str()
    t = late_multiplier(m)
    line_txt = line_text(q["locked_line"], m["ou_unit"])
    side_title = "Over" if side == "over" else "Under"
    outcome_id = outs[0]["id"] if side == "over" else outs[1]["id"]
    db.execute("UPDATE users SET balance = ROUND(balance - ?, 2) WHERE id = ?", (q["stake"], uid))
    prefix = "Limit bet" if via == "limit" else "Bet"
    log_activity(db, uid, "buy", -q["stake"], m,
                 f"{prefix}: Ⓜ{q['stake']:,.2f} on {side_title} {line_txt} (50/50, pays Ⓜ{q['shares']:,.2f})")
    if q["late"]:
        payee = m["created_by"] if m["created_by"] not in (None, uid) else None
        payee_name = creator_name(db, m) if payee else None
        db.execute("UPDATE users SET balance = ROUND(balance - ?, 2) WHERE id = ?", (q["late"], uid))
        log_activity(db, uid, "fee", -q["late"], m,
                     f"Late trading fee (×{fmt_number(t)}, {q['shares']:,.2f} shares at 50¢)"
                     + (f", paid to {payee_name}" if payee else ""))
        if payee:
            db.execute("UPDATE users SET balance = ROUND(balance + ?, 2) WHERE id = ?", (q["late"], payee))
            log_activity(db, payee, "earning", q["late"], m, f"Late trading fee from {user['username']}")
        else:
            add_to_lottery_pot(db, q["late"], "fee")
    db.execute("UPDATE markets SET ou_line = ?, line_pressure = ? WHERE id = ?", (q["new_line"], q["pressure"], market_id))
    cur = db.execute(
        "INSERT INTO line_bets (user_id, market_id, side, stake, locked_line, status, created_at) "
        "VALUES (?, ?, ?, ?, ?, 'open', ?)",
        (uid, market_id, side, q["stake"], q["locked_line"], now),
    )
    db.execute(
        "INSERT INTO trades (user_id, market_id, outcome_id, side, shares, amount, created_at, via) "
        "VALUES (?, ?, ?, 'for', ?, ?, ?, ?)",
        (uid, market_id, outcome_id, q["shares"], q["stake"], now, via or "line"),
    )
    return {**q, "bet_id": cur.lastrowid}


def execute_line_bet(db, user_id, market_id, side, stake, worst_line=None):
    """Place a 50/50 Moving-Line Over/Under bet, move the line, and process triggered line limit orders."""
    db.execute("BEGIN IMMEDIATE")
    try:
        m = db.execute("SELECT * FROM markets WHERE id = ?", (market_id,)).fetchone()
        if m is None:
            raise TradeError("Market not found.")
        if not is_moving_line(m):
            raise TradeError("This market is not a moving-line market.")
        if market_state(m) != "open":
            raise TradeError("This market is no longer accepting bets.")
        block = trade_block_reason(db, user_id, market_id) or overdue_block(db, user_id)
        if block:
            raise TradeError(block)
        block = opposite_side_block(db, user_id, market_id, side)
        if block:
            raise TradeError(block)
        outs = get_outcomes(db, market_id)
        user = db.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
        fee = entry_fee_due(db, m, user_id)
        preview = quote_moving_line_bet(m, side, stake, balance=user["balance"], fee=fee)
        if worst_line is not None:
            if side == "over" and preview["locked_line"] > worst_line + 1e-9:
                raise TradeError(
                    f"The line moved while you were looking — this bet would now lock at "
                    f"{line_text(preview['locked_line'], m['ou_unit'])}. Reload and try again.")
            if side == "under" and preview["locked_line"] < worst_line - 1e-9:
                raise TradeError(
                    f"The line moved while you were looking — this bet would now lock at "
                    f"{line_text(preview['locked_line'], m['ou_unit'])}. Reload and try again.")
        res = _apply_line_bet(db, m, outs, user, side, stake)
        snapshot_prices(db, market_id, m["b"])
        process_line_limit_orders(db, market_id)
        db.execute("COMMIT")
        bonus_note = ""
        if black_friday_active():
            paid = award_black_friday(db, user_id)
            if paid:
                bonus_note = f" Black Friday bonus: +Ⓜ{paid:,.0f}!"
        side_title = "Over" if side == "over" else "Under"
        line_txt = line_text(res["locked_line"], m["ou_unit"])
        new_txt = line_text(res["new_line"], m["ou_unit"])
        fee_bits = []
        if res["fee"]:
            fee_bits.append(f"Ⓜ{res['fee']:,.0f} entry fee")
        if res["late"]:
            fee_bits.append(f"Ⓜ{res['late']:,.2f} late fee")
        extra = f" (plus {' and '.join(fee_bits)})" if fee_bits else ""
        return (f"Bet Ⓜ{res['stake']:,.2f} on {side_title} {line_txt} (pays Ⓜ{res['shares']:,.2f} if right){extra}. "
                f"Line is now {new_txt}.{bonus_note}")
    except Exception:
        db.execute("ROLLBACK")
        raise


def cashout_line_bet(db, user_id, bet_id, min_net=None):
    """Cash out an open Moving-Line bet early using the formula and move the line back. `min_net` is the amount
    the page showed: if the line has moved since and it would now pay less, nothing happens."""
    db.execute("BEGIN IMMEDIATE")
    try:
        bet = db.execute("SELECT * FROM line_bets WHERE id = ?", (bet_id,)).fetchone()
        if bet is None or bet["user_id"] != user_id:
            raise TradeError("Bet not found.")
        if bet["status"] != "open":
            raise TradeError("That bet is already closed.")
        m = db.execute("SELECT * FROM markets WHERE id = ?", (bet["market_id"],)).fetchone()
        if m is None or not is_moving_line(m) or market_state(m) != "open":
            raise TradeError("This market is no longer open for cash-outs.")
        block = trade_block_reason(db, user_id, m["id"])
        if block:
            raise TradeError(block)
        outs = get_outcomes(db, m["id"])
        user = db.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
        q = quote_moving_line_cashout(m, bet, move_line=True)
        if min_net is not None and q["net"] < min_net - 0.005:
            raise TradeError(f"The line moved since you loaded the page, so this bet now pays Ⓜ{q['net']:,.2f} instead "
                             f"of Ⓜ{min_net:,.2f}. Nothing was sold; check the new value and try again.")
        now = now_str()
        t = late_multiplier(m)
        side_title = "Over" if bet["side"] == "over" else "Under"
        line_txt = line_text(bet["locked_line"], m["ou_unit"])
        outcome_id = outs[0]["id"] if bet["side"] == "over" else outs[1]["id"]
        db.execute("UPDATE markets SET ou_line = ?, line_pressure = ? WHERE id = ?", (q["new_line"], q["pressure"], m["id"]))
        db.execute("UPDATE line_bets SET status = 'cashed_out', payout = ?, closed_at = ? WHERE id = ?",
                   (q["gross"], now, bet_id))
        if q["gross"] > 0:
            db.execute("UPDATE users SET balance = ROUND(balance + ?, 2) WHERE id = ?", (q["gross"], user_id))
        log_activity(db, user_id, "sell", q["gross"], m,
                     f"Cashed out {side_title} {line_txt} (Ⓜ{bet['stake']:,.2f} stake) for Ⓜ{q['gross']:,.2f}")
        if q["late"]:
            payee = m["created_by"] if m["created_by"] not in (None, user_id) else None
            payee_name = creator_name(db, m) if payee else None
            db.execute("UPDATE users SET balance = ROUND(balance - ?, 2) WHERE id = ?", (q["late"], user_id))
            log_activity(db, user_id, "fee", -q["late"], m,
                         f"Late trading fee (×{fmt_number(t)}, cash-out of {side_title} {line_txt})"
                         + (f", paid to {payee_name}" if payee else ""))
            if payee:
                db.execute("UPDATE users SET balance = ROUND(balance + ?, 2) WHERE id = ?", (q["late"], payee))
                log_activity(db, payee, "earning", q["late"], m, f"Late trading fee from {user['username']}")
            else:
                add_to_lottery_pot(db, q["late"], "fee")
        db.execute(
            "INSERT INTO trades (user_id, market_id, outcome_id, side, shares, amount, created_at, via) "
            "VALUES (?, ?, ?, 'for', ?, ?, ?, 'cashout')",
            (user_id, m["id"], outcome_id, -cents(2.0 * bet["stake"]), -q["gross"], now),
        )
        snapshot_prices(db, m["id"], m["b"])
        process_line_limit_orders(db, m["id"])
        db.execute("COMMIT")
        new_txt = line_text(q["new_line"], m["ou_unit"])
        late_txt = f" (after a Ⓜ{q['late']:,.2f} late fee)" if q["late"] else ""
        return f"Cashed out {side_title} {line_txt} for Ⓜ{q['net']:,.2f}{late_txt}. Line is now {new_txt}."
    except Exception:
        db.execute("ROLLBACK")
        raise


def _try_fill_line_limit_order(db, m, outs, order):
    """Attempt to fill a triggered Moving-Line limit order up to its target_line and user's cash.
    Must be called inside an open transaction."""
    uid = order["user_id"]
    market_id = m["id"]
    if trade_block_reason(db, uid, market_id) or overdue_block(db, uid):
        return None
    user = db.execute("SELECT * FROM users WHERE id = ?", (uid,)).fetchone()
    if user is None:
        return None
    side = "over" if order["outcome_id"] == outs[0]["id"] else "under"
    if opposite_side_block(db, uid, market_id, side):  # waits until they no longer hold the other side
        return None
    target = round_tenth(order["target_line"])
    rem_cents = lmsr.to_cents(order["remaining"])
    if rem_cents < lmsr.to_cents(MIN_BET):
        return None
    fee = entry_fee_due(db, m, uid)

    def fits(stake_c):
        st = lmsr.from_cents(stake_c)
        try:
            q = quote_moving_line_bet(m, side, st, balance=user["balance"], fee=fee)
        except TradeError:
            return False
        return (q["locked_line"] <= target + 1e-9) if side == "over" else (q["locked_line"] >= target - 1e-9)

    min_c = lmsr.to_cents(MIN_BET)
    if not fits(min_c):
        return None
    if fits(rem_cents):
        fill_c = rem_cents
    else:
        lo, hi, best = min_c, rem_cents, min_c
        while lo <= hi:
            mid_c = (lo + hi) // 2
            if fits(mid_c):
                best = mid_c
                lo = mid_c + 1
            else:
                hi = mid_c - 1
        fill_c = best
    stake = lmsr.from_cents(fill_c)
    res = _apply_line_bet(db, m, outs, user, side, stake, via="limit")
    new_rem_c = max(0, rem_cents - fill_c)
    new_rem = lmsr.from_cents(new_rem_c)
    new_status = "filled" if new_rem_c < min_c else "open"
    db.execute("UPDATE limit_orders SET remaining = ?, status = ?, updated_at = ? WHERE id = ?",
               (new_rem, new_status, now_str(), order["id"]))
    return {"order_id": order["id"], "user_id": uid, "side": side,
            "stake": res["stake"], "locked_line": res["locked_line"], "new_line": res["new_line"]}


def process_line_limit_orders(db, market_id, max_steps=50):
    """Fill triggered open Moving-Line limit orders in best-target-line then FIFO order.
    Must be called inside an open DB transaction."""
    m = db.execute("SELECT * FROM markets WHERE id = ?", (market_id,)).fetchone()
    if m is None or not is_moving_line(m) or market_state(m) != "open":
        return []
    fills = []
    skipped = {}
    for _ in range(max_steps):
        m = db.execute("SELECT * FROM markets WHERE id = ?", (market_id,)).fetchone()
        outs = get_outcomes(db, market_id)
        if len(outs) < 2:
            break
        cur_line = exact_line(m["ou_line"])
        orders = db.execute(
            "SELECT * FROM limit_orders WHERE market_id = ? AND status = 'open' AND target_line IS NOT NULL ORDER BY id ASC",
            (market_id,),
        ).fetchall()
        candidates = []
        for o in orders:
            tl = round_tenth(o["target_line"])
            is_over = (o["outcome_id"] == outs[0]["id"])
            if is_over and cur_line <= tl + 1e-9:
                candidates.append((-(tl - cur_line), o["id"], o))
            elif (not is_over) and cur_line >= tl - 1e-9:
                candidates.append((-(cur_line - tl), o["id"], o))
        if not candidates:
            break
        candidates.sort(key=lambda x: (x[0], x[1]))
        filled_any = False
        for _, oid, order in candidates:
            u_row = db.execute("SELECT balance FROM users WHERE id = ?", (order["user_id"],)).fetchone()
            state_key = (lmsr.to_cents(u_row["balance"]) if u_row else 0, cur_line)
            if skipped.get(oid) == state_key:
                continue
            res = _try_fill_line_limit_order(db, m, outs, order)
            if res is not None:
                fills.append(res)
                skipped.pop(oid, None)
                filled_any = True
                break
            skipped[oid] = state_key
        if not filled_any:
            break
    if fills:
        snapshot_prices(db, market_id, m["b"])
    return fills


def place_line_limit_order(db, user_id, market_id, outcome_id, stake, target_line):
    """Create a standing Moving-Line limit order (Over at <= target_line, Under at >= target_line)."""
    if not math.isfinite(stake) or stake > MAX_TRADE_VALUE:
        raise TradeError(f"Enter an amount up to {MAX_TRADE_VALUE:,.0f}.")
    stake = cents(stake)
    if stake < MIN_BET - EPS:
        raise TradeError(f"Minimum bet is Ⓜ{MIN_BET:.0f}.")
    if not math.isfinite(target_line) or abs(target_line) >= 1e9:
        raise TradeError("Enter a valid target line.")
    target_line = round_tenth(target_line)
    db.execute("BEGIN IMMEDIATE")
    try:
        m = db.execute("SELECT * FROM markets WHERE id = ?", (market_id,)).fetchone()
        if m is None or not is_moving_line(m):
            raise TradeError("Market not found.")
        if market_state(m) != "open":
            raise TradeError("This market is no longer accepting bets.")
        block = trade_block_reason(db, user_id, market_id) or overdue_block(db, user_id)
        if block:
            raise TradeError(block)
        if m["line_min"] is not None and target_line < m["line_min"]:
            raise TradeError(f"Target line can't be below the market minimum ({ou_text(m['line_min'], m['ou_unit'])}).")
        if m["line_max"] is not None and target_line > m["line_max"]:
            raise TradeError(f"Target line can't be above the market maximum ({ou_text(m['line_max'], m['ou_unit'])}).")
        outs = get_outcomes(db, market_id)
        ids = [o["id"] for o in outs]
        if outcome_id not in ids:
            raise TradeError("Unknown outcome.")
        side_title = "Over" if outcome_id == outs[0]["id"] else "Under"
        both = opposite_side_block(db, user_id, market_id, "over" if outcome_id == outs[0]["id"] else "under")
        if both:
            raise TradeError(both)
        cond = "or lower" if outcome_id == outs[0]["id"] else "or higher"
        tl_txt = ou_text(target_line, m["ou_unit"])
        now = now_str()
        cur = db.execute(
            "INSERT INTO limit_orders (user_id, market_id, outcome_id, side, action, limit_price, target_line, "
            "amount, remaining, status, created_at, updated_at) VALUES (?, ?, ?, 'for', 'buy', 0.5, ?, ?, ?, 'open', ?, ?)",
            (user_id, market_id, outcome_id, target_line, stake, stake, now, now),
        )
        oid = cur.lastrowid
        fills = process_line_limit_orders(db, market_id)
        order = db.execute("SELECT * FROM limit_orders WHERE id = ?", (oid,)).fetchone()
        db.execute("COMMIT")
        my_fills = [f for f in fills if f["order_id"] == oid]
        filled_stake = sum(f["stake"] for f in my_fills)
        if order["status"] == "filled":
            locked_txt = line_text(my_fills[-1]["locked_line"], m["ou_unit"])
            return f"Limit bet filled immediately: Ⓜ{filled_stake:,.2f} on {side_title} {locked_txt} (target {tl_txt})."
        if my_fills:
            return (f"Limit bet partially filled (Ⓜ{filled_stake:,.2f} on {side_title}). "
                    f"Remaining Ⓜ{order['remaining']:,.2f} stays open at {tl_txt} {cond}.")
        return (f"Limit bet placed: Ⓜ{stake:,.2f} on {side_title} at {tl_txt} {cond}. "
                f"Your cash stays spendable until it triggers.")
    except Exception:
        db.execute("ROLLBACK")
        raise


def resolve_market(db, market_id, outcome_id, resolved_by=None, automatic=False):
    """Pay out a market. `automatic` is used when a challenge window ends: it only goes ahead if the proposed
    result is still the same, the window is over and nobody has an unhandled dispute."""
    db.execute("BEGIN IMMEDIATE")
    try:
        m = db.execute("SELECT * FROM markets WHERE id = ?", (market_id,)).fetchone()
        if m is None or m["status"] != "open":
            raise TradeError("Only unresolved markets can be resolved.")
        if outcome_id not in [o["id"] for o in get_outcomes(db, market_id)]:
            raise TradeError("Unknown outcome.")
        if automatic:
            if (m["proposed_outcome_id"] != outcome_id or not m["finalizes_at"] or m["finalizes_at"] > now_str()
                    or db.execute("SELECT 1 FROM disputes WHERE market_id = ? AND handled_at IS NULL",
                                  (market_id,)).fetchone()):
                raise TradeError("Not ready to finalize.")
        if is_moving_line(m):
            actual = m["ou_result"]
            if actual is None:
                raise TradeError("Actual measured result is missing for this moving-line market.")
            now = now_str()
            act_txt = ou_text(actual, m["ou_unit"])
            open_bets = db.execute(
                "SELECT * FROM line_bets WHERE market_id = ? AND status = 'open' ORDER BY id", (market_id,)
            ).fetchall()
            winners_count = 0
            for bet in open_bets:
                line_txt = line_text(bet["locked_line"], m["ou_unit"], actual)
                side_title = "Over" if bet["side"] == "over" else "Under"
                if abs(float(actual) - float(bet["locked_line"])) < 1e-9:
                    payout = cents(bet["stake"])
                    db.execute("UPDATE users SET balance = ROUND(balance + ?, 2) WHERE id = ?", (payout, bet["user_id"]))
                    db.execute("UPDATE line_bets SET status = 'pushed', payout = ?, closed_at = ? WHERE id = ?",
                               (payout, now, bet["id"]))
                    log_activity(db, bet["user_id"], "refund", payout, m,
                                 f"Push: actual {act_txt} matched your line {line_txt} — Ⓜ{payout:,.2f} refunded")
                elif ((bet["side"] == "over" and float(actual) > float(bet["locked_line"])) or
                      (bet["side"] == "under" and float(actual) < float(bet["locked_line"]))):
                    payout = cents(2.0 * bet["stake"])
                    winners_count += 1
                    db.execute("UPDATE users SET balance = ROUND(balance + ?, 2) WHERE id = ?", (payout, bet["user_id"]))
                    db.execute("UPDATE line_bets SET status = 'won', payout = ?, closed_at = ? WHERE id = ?",
                               (payout, now, bet["id"]))
                    log_activity(db, bet["user_id"], "payout", payout, m,
                                 f"Won: {side_title} {line_txt} (actual {act_txt}) paid Ⓜ{payout:,.2f}")
                else:
                    db.execute("UPDATE line_bets SET status = 'lost', payout = 0, closed_at = ? WHERE id = ?",
                               (now, bet["id"]))
                    log_activity(db, bet["user_id"], "loss", 0, m,
                                 f"Lost: {side_title} {line_txt} (actual {act_txt}) paid nothing")
            db.execute("UPDATE markets SET status = 'resolved', resolved_outcome_id = ?, resolved_at = ?, "
                       "resolved_by = ?, leftover_paid = 0 WHERE id = ?",
                       (outcome_id, now, resolved_by, market_id))
            db.execute("UPDATE disputes SET handled_at = ? WHERE market_id = ? AND handled_at IS NULL",
                       (now, market_id))
            db.execute("UPDATE limit_orders SET status = 'cancelled', updated_at = ? "
                       "WHERE market_id = ? AND status = 'open'", (now, market_id))
            db.execute("COMMIT")
            return winners_count
        outs = {o["id"]: o["label"] for o in get_outcomes(db, market_id)}
        # Winning positions: 'for' on the winning outcome, and 'against' on any other outcome in this market.
        winners_for = db.execute("SELECT user_id, shares, outcome_id, side FROM positions "
                                 "WHERE outcome_id = ? AND side = 'for' AND shares > 1e-9", (outcome_id,)).fetchall()
        winners_against = db.execute("SELECT p.user_id, p.shares, p.outcome_id, p.side FROM positions p "
                                     "JOIN outcomes o ON o.id = p.outcome_id "
                                     "WHERE o.market_id = ? AND p.outcome_id != ? AND p.side = 'against' AND p.shares > 1e-9",
                                     (market_id, outcome_id)).fetchall()
        winners = list(winners_for) + list(winners_against)
        for w in winners:
            db.execute("UPDATE users SET balance = ROUND(balance + ?, 2) WHERE id = ?", (w["shares"], w["user_id"]))
            lbl = side_label(outs[w["outcome_id"]], w["side"])
            log_activity(db, w["user_id"], "payout", w["shares"], m,
                         f"Won: {w['shares']:,.2f} “{lbl}” shares paid Ⓜ1 each")
        # Whatever is left in the pot after paying Ⓜ1 per winning share goes to the winners in proportion to their
        # unhedged winning shares (see leftover_and_weights). If the pot is short, the house covers the gap.
        # Positions aren't changed by paying out, so computing this after the Ⓜ1 payments above is fine.
        leftover, weights = leftover_and_weights(db, market_id, outcome_id)
        total_weight = sum(weights.values())
        leftover_paid = 0.0
        if leftover >= 0.01 and total_weight > EPS:
            for uid, weight in weights.items():
                cut = math.floor(leftover * weight / total_weight * 100) / 100
                if cut >= 0.01:
                    db.execute("UPDATE users SET balance = ROUND(balance + ?, 2) WHERE id = ?", (cut, uid))
                    log_activity(db, uid, "payout", cut, m,
                                 f"Bonus: your share of the Ⓜ{leftover:,.2f} left in the pot")
                    leftover_paid += cut
        for p in db.execute("SELECT p.user_id, p.shares, p.outcome_id, p.side FROM positions p JOIN outcomes o "
                            "ON o.id = p.outcome_id WHERE o.market_id = ? AND p.shares > 1e-9 AND "
                            "((p.side = 'for' AND p.outcome_id != ?) OR (p.side = 'against' AND p.outcome_id = ?))",
                            (market_id, outcome_id, outcome_id)).fetchall():
            lbl = side_label(outs[p["outcome_id"]], p["side"])
            log_activity(db, p["user_id"], "loss", 0, m,
                         f"Lost: {p['shares']:,.2f} “{lbl}” shares paid nothing")
        db.execute("UPDATE markets SET status = 'resolved', resolved_outcome_id = ?, resolved_at = ?, "
                   "resolved_by = ?, leftover_paid = ? WHERE id = ?",
                   (outcome_id, now_str(), resolved_by, cents(leftover_paid), market_id))
        db.execute("UPDATE disputes SET handled_at = ? WHERE market_id = ? AND handled_at IS NULL",
                   (now_str(), market_id))
        db.execute("UPDATE limit_orders SET status = 'cancelled', updated_at = ? "
                   "WHERE market_id = ? AND status = 'open'", (now_str(), market_id))
        db.execute("COMMIT")
        return len(winners)
    except Exception:
        db.execute("ROLLBACK")
        raise


def propose_result(db, market_id, outcome_id, admin_id):
    """An admin names the winner. Nobody is paid yet: the result finalizes after the challenge window.
    Proposing again (e.g. after a dispute) replaces the proposal, restarts the window and clears disputes."""
    db.execute("BEGIN IMMEDIATE")
    try:
        m = db.execute("SELECT * FROM markets WHERE id = ?", (market_id,)).fetchone()
        if m is None or m["status"] != "open":
            raise TradeError("Only unresolved markets can have a result proposed.")
        if datetime.now() < parse_dt(m["closes_at"]):
            raise TradeError("Betting hasn't closed yet. Propose a result once it has.")
        if outcome_id not in [o["id"] for o in get_outcomes(db, market_id)]:
            raise TradeError("Unknown outcome.")
        now = datetime.now()
        db.execute("UPDATE markets SET proposed_outcome_id = ?, proposed_by = ?, proposed_at = ?, finalizes_at = ? "
                   "WHERE id = ?", (outcome_id, admin_id, now.strftime("%Y-%m-%d %H:%M:%S"),
                                    (now + DISPUTE_WINDOW).strftime("%Y-%m-%d %H:%M:%S"), market_id))
        db.execute("UPDATE disputes SET handled_at = ? WHERE market_id = ? AND handled_at IS NULL",
                   (now_str(), market_id))
        db.execute("COMMIT")
    except Exception:
        db.execute("ROLLBACK")
        raise


def retract_result(db, market_id):
    """Take back a proposed result before it finalizes."""
    db.execute("BEGIN IMMEDIATE")
    try:
        m = db.execute("SELECT * FROM markets WHERE id = ?", (market_id,)).fetchone()
        if m is None or m["status"] != "open" or m["proposed_outcome_id"] is None:
            raise TradeError("There's no proposed result to withdraw.")
        db.execute("UPDATE markets SET proposed_outcome_id = NULL, proposed_by = NULL, proposed_at = NULL, "
                   "finalizes_at = NULL, ou_result = NULL WHERE id = ?", (market_id,))
        if m["stock_ticker"]:  # don't let the stock checker propose the same thing straight back
            db.execute("UPDATE markets SET stock_status = 'manual', stock_note = ? WHERE id = ?",
                       ("The proposed result was withdrawn, so an admin resolves this one by hand.", market_id))
        db.execute("UPDATE disputes SET handled_at = ? WHERE market_id = ? AND handled_at IS NULL",
                   (now_str(), market_id))
        db.execute("COMMIT")
    except Exception:
        db.execute("ROLLBACK")
        raise


def finalize_due(db):
    """Pay out every market whose challenge window ended with no unhandled dispute. Called on each request,
    so results settle on time without a background job."""
    due = db.execute("SELECT id, proposed_outcome_id, proposed_by FROM markets WHERE status = 'open' "
                     "AND proposed_outcome_id IS NOT NULL AND finalizes_at <= ?", (now_str(),)).fetchall()
    for m in due:
        try:
            resolve_market(db, m["id"], m["proposed_outcome_id"], m["proposed_by"], automatic=True)
        except TradeError:
            pass  # a dispute arrived, or another request already finalized it


def add_dispute(db, user_id, market_id, reason):
    m = db.execute("SELECT * FROM markets WHERE id = ?", (market_id,)).fetchone()
    if m is None or m["status"] != "open" or m["proposed_outcome_id"] is None:
        raise TradeError("There's no proposed result to dispute.")
    if not db.execute("SELECT 1 FROM trades WHERE user_id = ? AND market_id = ? LIMIT 1",
                      (user_id, market_id)).fetchone():
        raise TradeError("Only people who traded in this market can dispute its result.")
    if not 10 <= len(reason) <= 500:
        raise TradeError("Explain the problem in 10–500 characters.")
    if db.execute("SELECT 1 FROM disputes WHERE market_id = ? AND user_id = ? AND handled_at IS NULL",
                  (market_id, user_id)).fetchone():
        raise TradeError("You already disputed this result.")
    db.execute("INSERT INTO disputes (market_id, user_id, reason, created_at) VALUES (?, ?, ?, ?)",
               (market_id, user_id, reason, now_str()))


def cancel_market(db, market_id):
    """Void a market: everyone gets back what they net-spent on it."""
    db.execute("BEGIN IMMEDIATE")
    try:
        m = db.execute("SELECT * FROM markets WHERE id = ?", (market_id,)).fetchone()
        if m is None or m["status"] != "open":
            raise TradeError("Only unresolved markets can be cancelled.")
        rows = db.execute("SELECT user_id, SUM(amount) AS net FROM trades WHERE market_id = ? GROUP BY user_id",
                          (market_id,)).fetchall()
        for r in rows:
            if r["net"] > 0:
                db.execute("UPDATE users SET balance = ROUND(balance + ?, 2) WHERE id = ?", (r["net"], r["user_id"]))
            log_activity(db, r["user_id"], "refund", max(r["net"], 0), m, "Refund: market cancelled")
        refund_entry_fees(db, market_id, reason="Entry fee refunded: market cancelled")
        # A proposed or disputed result is moot once the market is void.
        db.execute("UPDATE disputes SET handled_at = ? WHERE market_id = ? AND handled_at IS NULL",
                   (now_str(), market_id))
        db.execute("UPDATE markets SET status = 'cancelled', resolved_at = ?, proposed_outcome_id = NULL, "
                   "proposed_by = NULL, proposed_at = NULL, finalizes_at = NULL WHERE id = ?", (now_str(), market_id))
        db.execute("UPDATE limit_orders SET status = 'cancelled', updated_at = ? "
                   "WHERE market_id = ? AND status = 'open'", (now_str(), market_id))
        if is_moving_line(m):
            db.execute("UPDATE line_bets SET status = 'refunded', payout = stake, closed_at = ? "
                       "WHERE market_id = ? AND status = 'open'", (now_str(), market_id))
        db.execute("COMMIT")
    except Exception:
        db.execute("ROLLBACK")
        raise


def delete_market(db, market_id):
    """Remove a market entirely. If it was never settled, everyone's net spend is refunded first.
    Payouts from an already-resolved market are kept."""
    db.execute("BEGIN IMMEDIATE")
    try:
        m = db.execute("SELECT * FROM markets WHERE id = ?", (market_id,)).fetchone()
        if m is None:
            raise TradeError("Market not found.")
        if m["status"] == "open":
            for r in db.execute("SELECT user_id, SUM(amount) AS net FROM trades WHERE market_id = ? GROUP BY user_id",
                                (market_id,)).fetchall():
                if r["net"] > 0:
                    db.execute("UPDATE users SET balance = ROUND(balance + ?, 2) WHERE id = ?",
                               (r["net"], r["user_id"]))
                log_activity(db, r["user_id"], "refund", max(r["net"], 0), m, "Refund: market deleted")
            refund_entry_fees(db, market_id, reason="Entry fee refunded: market deleted")
        db.execute("DELETE FROM positions WHERE outcome_id IN (SELECT id FROM outcomes WHERE market_id = ?)",
                   (market_id,))
        db.execute("UPDATE proposals SET market_id = NULL WHERE market_id = ?", (market_id,))
        db.execute("UPDATE lottery_draws SET market_id = NULL WHERE market_id = ?", (market_id,))
        for table in ("market_stars", "line_bets", "limit_orders", "trades", "price_history", "comments", "market_blocks", "market_entries",
                      "disputes", "clarifications", "outcomes"):
            db.execute(f"DELETE FROM {table} WHERE market_id = ?", (market_id,))
        db.execute("DELETE FROM markets WHERE id = ?", (market_id,))
        db.execute("COMMIT")
    except Exception:
        db.execute("ROLLBACK")
        raise


def create_market(db, question, description, category, closes_at, labels, b, created_by=None,
                  rules_source="", rules_otherwise="", ou_line=None, ou_unit="", charge_fee=False,
                  stock_ticker=None, stock_date=None, line_step=None, line_min=None, line_max=None):
    db.execute("BEGIN IMMEDIATE")
    try:
        if charge_fee:  # an admin making a market directly pays the same fee as a proposer
            bal = db.execute("SELECT balance FROM users WHERE id = ?", (created_by,)).fetchone()["balance"]
            if bal + EPS < CREATION_FEE:
                raise TradeError(f"Making a market costs Ⓜ{CREATION_FEE:,.0f}. You have Ⓜ{bal:,.2f}.")
            db.execute("UPDATE users SET balance = ROUND(balance - ?, 2) WHERE id = ?", (CREATION_FEE, created_by))
            log_activity(db, created_by, "fee", -CREATION_FEE, None, f"Market creation fee: “{question}”")
        cur = db.execute(
            "INSERT INTO markets (question, description, category, b, closes_at, created_by, created_at, "
            "rules_source, rules_otherwise, ou_line, ou_unit, stock_ticker, stock_date, line_step, line_min, line_max) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (question, description, category, b, closes_at, created_by, now_str(), rules_source, rules_otherwise,
             ou_line, ou_unit or "", stock_ticker, stock_date, line_step, line_min, line_max))
        mid = cur.lastrowid
        if line_step is not None:
            db.execute("UPDATE markets SET line_anchor = ou_line, line_pressure = 0 WHERE id = ?", (mid,))
        for i, label in enumerate(labels):
            db.execute("INSERT INTO outcomes (market_id, label, position) VALUES (?, ?, ?)", (mid, label, i))
        snapshot_prices(db, mid, b)
        db.execute("COMMIT")
        return mid
    except Exception:
        db.execute("ROLLBACK")
        raise


# ---------------------------------------------------------------- auth & csrf

def csrf_token():
    if "_csrf" not in session:
        session["_csrf"] = secrets.token_hex(16)
    return session["_csrf"]


@app.before_request
def load_user_and_check_csrf():
    g.user = None
    g.owner_id = owner_id(get_db())
    if session.get("uid"):
        db = get_db()
        g.user = db.execute("SELECT * FROM users WHERE id = ?", (session["uid"],)).fetchone()
        if g.user is None:
            session.pop("uid")
        elif session.get("gen", 0) != g.user["session_gen"]:
            log_event("session_expired", user=g.user, detail="password changed or reset since this session started")
            session.clear()  # password changed elsewhere: this session is no longer valid
            g.user = None
        elif g.user["id"] == g.owner_id and not g.user["is_admin"]:
            db.execute("UPDATE users SET is_admin = 1 WHERE id = ?", (g.user["id"],))  # owner is always admin
            g.user = db.execute("SELECT * FROM users WHERE id = ?", (g.user["id"],)).fetchone()
    if request.endpoint not in PWA_ENDPOINTS and request.endpoint not in HOUSEKEEPING_SKIP:
        _run_housekeeping(get_db())
    if request.method == "POST":
        token = request.form.get("csrf_token", "")
        if not token or not secrets.compare_digest(token, session.get("_csrf", "")):
            log_event("csrf_failed", detail=f"{request.method} {request.endpoint}")
            abort(400, "Your form expired. Go back, reload the page and try again.")


EMAIL_EXEMPT = {"account_email", "logout", "static", "how_it_works", "version_info", "manifest", "service_worker", "offline"}
# files the browser fetches on its own (app install, offline support): no per-request bookkeeping needed
PWA_ENDPOINTS = {"static", "manifest", "service_worker", "offline"}
# fast interactive API/toggle endpoints that don't need periodic settlement scans
HOUSEKEEPING_SKIP = {"quote", "casino_slots", "casino_plinko", "casino_mines_start", "casino_mines_reveal",
                     "casino_mines_cashout", "casino_hilo_start", "casino_hilo_guess", "casino_hilo_cashout",
                     "casino_tower_start", "casino_tower_pick", "casino_tower_cashout", "toggle_star_market"}
HOUSEKEEPING_TTL = 15.0  # seconds between periodic settlement scans in production (tests always run immediately)
_housekeeping_last = {}


def _run_housekeeping(db):
    now_t = time.time()
    if not app.config.get("TESTING"):
        if now_t - _housekeeping_last.get(DB_PATH, 0.0) < HOUSEKEEPING_TTL:
            return
        _housekeeping_last[DB_PATH] = now_t
    finalize_due(db)
    collect_overdue_loans(db)
    maybe_check_stocks(db)
    settle_black_friday(db)
    set_missing_tax_marks(db)
    settle_due_lottery(db)
    settle_due_jobs(db)
    ensure_all_bracket_markets(db)


@app.before_request
def require_confirmed_email():
    """Logged-in accounts without a confirmed email are sent to add one first (existing accounts after the switch
    to emails, and new accounts until they type in their code)."""
    if g.get("user") is not None and not g.user["email_verified"] and request.endpoint not in EMAIL_EXEMPT:
        if request.endpoint == "quote":
            return jsonify(ok=False, error="Confirm your email first."), 403
        return redirect(url_for("account_email"))


# ---------------------------------------------------------------- alt detection (see security.py)

DEVICE_COOKIE = "mams_did"
SIGHTING_EVERY = 1800  # seconds between re-checks of a logged-in visitor (sessions last 30 days)
HOLD_ALLOWED = {"logout", "account_email", "change_password"}  # the only POSTs a held account may make


@app.before_request
def device_cookie():
    """Give every browser a random ID cookie. Clearing cookies resets it, so it's only one clue among several."""
    if request.endpoint in PWA_ENDPOINTS:
        return
    did = request.cookies.get(DEVICE_COOKIE, "")
    g.device_id = did if re.fullmatch(r"[0-9a-f]{32}", did) else ""
    if not g.device_id:
        g.device_id = secrets.token_hex(16)
        g.new_device = True


@app.after_request
def set_device_cookie(resp):
    if g.get("new_device"):
        resp.set_cookie(DEVICE_COOKIE, g.device_id, max_age=2 * 365 * 86400, httponly=True,
                        secure=PRODUCTION, samesite="Lax")
    return resp


@app.before_request
def hold_check():
    """Held accounts (flagged as a likely alt, waiting for an admin) can read everything but change nothing.
    Default-deny: any POST outside HOLD_ALLOWED is refused, so a new route is covered without remembering."""
    if (g.get("user") is not None and g.user["held"] and not g.user["is_admin"] and request.method == "POST"
            and request.endpoint not in HOLD_ALLOWED):
        log_event("hold_blocked", detail=f"{request.method} {request.endpoint}")
        flash("Your account is waiting for an admin to review it. You can look around, but you can't bet, claim, "
              "lend or post until it's approved.", "error")
        return redirect(referrer_or(url_for("index")))


@app.before_request
def periodic_sighting():
    u = g.get("user")
    if u is None or request.method != "GET" or request.endpoint in PWA_ENDPOINTS:
        return
    if time.time() - session.get("_seen", 0) < SIGHTING_EVERY:
        return
    session["_seen"] = time.time()
    db = get_db()
    try:
        if record_sighting(db, u["id"], u["username"]):
            log_event("sighting_new", user=u, detail="a new IP or device was seen on a page view")
            apply_risk(db, u["id"])
    except Exception:
        app.logger.exception("alt detection failed on a page view")


def record_sighting(db, uid, username, event=None, fp_raw=None, extra=None):
    """Remember this visitor's IP, device and browser fingerprint against the account, and (for sign-up, log-in and
    email confirmation) add a row to the login history. Loopback and private IPs are ignored as clues. Returns how
    many values were new for this account."""
    t = time.time()
    ip = (request.remote_addr or "")[:64]
    ua = request.headers.get("User-Agent", "")[:400]
    did = g.get("device_id", "")
    digest = security.fp_digest(fp_raw) if fp_raw else None
    fresh = 0
    values = []
    if security.usable_ip(ip):
        values += [("ip", ip), ("net", security.net_of(ip))]
    if did:
        values.append(("device", did))
    if digest:
        if digest["token"] and digest["token"] != did:
            values.append(("device", digest["token"]))
        values += list(digest["parts"].items())
    for kind, value in values:
        fresh += bool(security.record(db, uid, username, kind, value, t))
    if event:
        db.execute("INSERT INTO login_events (user_id, username, event, ip, ua, device_id, fp_hash, fp_json, created_at) "
                   "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                   (uid, username, event, ip, ua, did, digest["parts"].get("fp", "") if digest else "",
                    json.dumps({**(digest["meta"] if digest else {}), **(extra or {})}), t))
    return fresh


def risk_config(db):
    return {"common_nets": security.parse_network_list(get_setting(db, "common_networks")),
            "extra_blocked": security.parse_domain_list(get_setting(db, "email_blocked")),
            "extra_shady": security.parse_domain_list(get_setting(db, "email_shady")),
            "tz_name": os.environ.get("TZ", "America/New_York")}


def risk_pool(db):
    return security.email_pool(db)


def apply_risk(db, uid, pool=None, cfg=None):
    """Score an account and act on it. A new account (younger than NEW_ACCOUNT_DAYS) scoring at least HOLD_THRESHOLD,
    with evidence beyond IP/fingerprint, is held for admin approval. Anyone else over FLAG_THRESHOLD is only flagged.
    Held stays held until an admin decides; approved accounts are only re-flagged by a new kind of signal.
    Admins and the owner are never scored. Returns the new status (None if not scored)."""
    u = db.execute("SELECT * FROM users WHERE id = ?", (uid,)).fetchone()
    if u is None:
        return None
    if u["is_admin"] or uid == owner_id(db):
        db.execute("DELETE FROM user_risk WHERE user_id = ?", (uid,))
        db.execute("UPDATE users SET held = 0 WHERE id = ? AND held = 1", (uid,))
        return None
    r = security.compute_risk(db, uid, pool, **(cfg or risk_config(db)))
    cur = db.execute("SELECT * FROM user_risk WHERE user_id = ?", (uid,)).fetchone()
    status = cur["status"] if cur else "clear"
    ack = set(json.loads(cur["ack"])) if cur else set()
    reviewed = bool(cur and cur["reviewed_at"])  # an admin has already decided on this account: never auto-hold it
    try:
        age_days = (datetime.now() - parse_dt(u["created_at"])).days
    except ValueError:
        age_days = 9999
    if status == "held":
        new = "held"
    elif status == "approved":
        new = "flagged" if (r["kinds"] - ack) and r["score"] >= security.FLAG_THRESHOLD else "approved"
    elif (age_days < security.NEW_ACCOUNT_DAYS and r["score"] >= security.HOLD_THRESHOLD and r["qualifies"]
          and not reviewed):
        new = "held"
    elif r["score"] >= security.FLAG_THRESHOLD:
        new = "flagged"
    else:
        new = "clear"
    links = {str(k): v for k, v in r["links"].items()}
    db.execute(
        "INSERT INTO user_risk (user_id, score, level, reasons, links, status, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(user_id) DO UPDATE SET score = excluded.score, level = excluded.level, reasons = excluded.reasons, "
        "links = excluded.links, status = excluded.status, updated_at = excluded.updated_at",
        (uid, r["score"], r["level"], json.dumps(r["reasons"]), json.dumps(links), new, time.time()))
    top = "; ".join(t for _, _, t in r["reasons"][:3])
    if new == "held" and not u["held"]:
        db.execute("UPDATE users SET held = 1 WHERE id = ?", (uid,))
        log_audit("user.auto_hold", "user", uid, u["username"], f"Risk {r['score']}/100: {top}", system=True)
        log_event("risk_held", user_id=uid, username=u["username"], detail=f"risk {r['score']}/100: {top}")
    elif new != status:
        kind = {"flagged": "risk_reflagged" if status == "approved" else "risk_flagged", "clear": "risk_cleared"}.get(new)
        if kind:
            log_event(kind, user_id=uid, username=u["username"], detail=f"risk {r['score']}/100: {top}")
    if new != status:
        rescore_credit(db, uid, reason="risk status")  # a hold caps the score; clearing it lifts the cap
    return new


def track(db, uid, username, event, fp_raw="", extra=None):
    """Record a sign-up / log-in / email confirmation against the account and re-score it. If anything in the alt
    detection fails it's logged and ignored: it must never stop someone signing up or logging in."""
    try:
        record_sighting(db, uid, username, event, fp_raw, extra)
        return apply_risk(db, uid)
    except Exception:
        app.logger.exception("alt detection failed for %s", event)
        return None


def rescore(db, *uids):
    """Re-score accounts after something that can reveal an alt (a loan, an entry fee). A problem in the risk engine
    is logged and ignored: it must never get in the way of a trade or a loan."""
    try:
        for uid in {u for u in uids if u}:
            apply_risk(db, uid)
    except Exception:
        app.logger.exception("risk re-score failed")


def set_risk_status(db, uid, status):
    """An admin's decision on an account: 'approved' (clears any hold, remembers which signals they accepted) or
    'held'. Returns False if there's nothing to do."""
    row = db.execute("SELECT * FROM user_risk WHERE user_id = ?", (uid,)).fetchone()
    if status == "approved":
        kinds = sorted({k for p, k, _ in json.loads(row["reasons"]) if p > 0}) if row else []
        db.execute("INSERT INTO user_risk (user_id, status, ack, reviewed_by, reviewed_at, updated_at) "
                   "VALUES (?, 'approved', ?, ?, ?, ?) ON CONFLICT(user_id) DO UPDATE SET status = 'approved', "
                   "ack = excluded.ack, reviewed_by = excluded.reviewed_by, reviewed_at = excluded.reviewed_at",
                   (uid, json.dumps(kinds), g.user["username"], time.time(), time.time()))
        db.execute("UPDATE users SET held = 0 WHERE id = ?", (uid,))
    else:
        db.execute("INSERT INTO user_risk (user_id, status, reviewed_by, reviewed_at, updated_at) "
                   "VALUES (?, 'held', ?, ?, ?) ON CONFLICT(user_id) DO UPDATE SET status = 'held', "
                   "reviewed_by = excluded.reviewed_by, reviewed_at = excluded.reviewed_at",
                   (uid, g.user["username"], time.time(), time.time()))
        db.execute("UPDATE users SET held = 1 WHERE id = ?", (uid,))
    rescore_credit(db, uid, reason="review decision")
    return True


def login_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if g.user is None:
            flash("Log in to do that.", "error")
            return redirect(url_for("login", next=request.path))
        return view(*args, **kwargs)
    return wrapped


def owner_email_ok(email, verified):
    """With MAMS_OWNER_EMAIL set, the owner's account must have confirmed that address (any alias of it)."""
    if not OWNER_EMAIL:
        return True
    return bool(verified and email) and security.normalize_email(email)[1] == security.normalize_email(OWNER_EMAIL)[1]


def owner_id(db):
    if OWNER_USERNAME:
        row = db.execute("SELECT id, email, email_verified FROM users WHERE username = ?", (OWNER_USERNAME,)).fetchone()
        if row is not None and not owner_email_ok(row["email"], row["email_verified"]):
            return None
    else:
        row = db.execute("SELECT MIN(id) AS id FROM users").fetchone()
    return row["id"] if row else None


def is_owner():
    return g.get("user") is not None and g.user["id"] == g.get("owner_id")


def can_manage(target_id):
    """Owner can manage anyone. Other admins can only manage regular (non-admin) users."""
    if is_owner():
        return True
    if target_id == g.owner_id:
        return False
    target = get_db().execute("SELECT is_admin FROM users WHERE id = ?", (target_id,)).fetchone()
    return target is not None and not target["is_admin"]


NOT_ALLOWED = "Only the site owner can do that to an admin."


def safe_path(url, default):
    """`url` if it's a path on this site, else `default`. Rejects //host and /\\host (browsers read a backslash as
    a slash), schemes and control characters, so `next` parameters can't send people to another site."""
    url = url or ""
    if (not url.startswith("/") or url.startswith("//") or "\\" in url
            or any(ord(ch) < 32 or ord(ch) == 127 for ch in url)):
        return default
    parts = urlsplit(url)
    return url if not parts.scheme and not parts.netloc else default


def referrer_or(default):
    """The page the request came from, if it's on this site, else `default`."""
    parts = urlsplit(request.referrer or "")
    if parts.netloc and parts.netloc == request.host and parts.scheme in ("http", "https"):
        return safe_path(parts.path + (f"?{parts.query}" if parts.query else ""), default)
    return default


def back(default):
    """Redirect to the page a form came from (a same-site `next` path) or to `default`."""
    return redirect(safe_path(request.form.get("next", ""), default))

# Every admin action is written to audit_log (Admin -> Admin log). The key is stored; this map gives the label.
AUDIT_ACTIONS = {
    "market.create": "Created a market",
    "market.edit": "Edited a market",
    "market.cancel": "Cancelled a market (bets refunded)",
    "market.delete": "Deleted a market",
    "market.close_early": "Closed betting early",
    "market.reopen": "Reopened betting",
    "market.feature": "Featured a market",
    "market.unfeature": "Removed a market from featured",
    "market.clarify": "Added a rules clarification",
    "market.convert_ou": "Converted a market to Over/Under",
    "market.stock": "Set a market to resolve from a stock price",
    "market.stock_off": "Stopped a market resolving from a stock price",
    "market.block": "Blocked a user from a market",
    "market.unblock": "Unblocked a user from a market",
    "market.cancel_trade": "Cancelled and refunded a share purchase",
    "result.propose": "Proposed a result",
    "result.retract": "Withdrew a proposed result",
    "result.confirm": "Confirmed a disputed result",
    "proposal.approve": "Approved a market proposal",
    "proposal.reject": "Rejected a market proposal",
    "comment.hide": "Hid a comment",
    "comment.unhide": "Unhid a comment",
    "comment.delete": "Deleted a comment",
    "user.ban": "Banned a user from trading",
    "user.unban": "Allowed a user to trade again",
    "user.comment_mute": "Muted a user from commenting",
    "user.comment_unmute": "Allowed a user to comment again",
    "user.grant": "Adjusted a balance",
    "user.admin_on": "Made a user an admin",
    "user.admin_off": "Removed a user's admin role",
    "user.password_reset": "Reset a password",
    "user.delete": "Deleted an account",
    "site.announcement": "Changed the site announcement",
    "site.winter_theme": "Toggled the winter seasonal theme",
    "site.casino": "Turned the casino on or off",
    "user.auto_hold": "Automatically held a new account for review",
    "user.hold": "Held an account for review",
    "user.approve": "Approved an account",
    "user.bulk": "Bulk action on accounts",
    "security.rescan": "Re-scanned every account for alts",
    "security.lists": "Changed the email or network lists",
    "email.release": "Released a blocked email address",
    "loan.forgive": "Forgave a loan",
    "loan.extend": "Extended a loan's due date",
    "loan.cancel": "Cancelled a loan offer",
    "credit.adjust": "Adjusted a credit score",
    "credit.freeze": "Froze a user's borrowing",
    "credit.unfreeze": "Allowed a user to borrow again",
    "credit.limit": "Set or cleared a borrowing limit override",
    "credit.recompute": "Recomputed every credit score",
    "credit.config": "Changed the credit score model",
    "lottery.adjust_pot": "Adjusted the weekly lottery pot",
    "lottery.cancel_ticket": "Cancelled and refunded a lottery ticket",
    "lottery.draw_early": "Ran the weekly lottery draw early",
    "bracket.create": "Created a bracket",
    "bracket.result": "Entered a bracket result",
    "bracket.undo": "Took back a bracket result",
    "bracket.cancel": "Cancelled a bracket",
}


def log_audit(action, target_type, target_id, label="", detail="", system=False):
    """Record an admin action. Call it after the action succeeded (failed or forbidden attempts aren't logged).
    Names are copied in, with no foreign keys, so the log survives deleted accounts and markets. A logging
    failure never undoes the action. `system=True` records an automatic action (actor "system")."""
    assert action in AUDIT_ACTIONS, action
    try:
        actor_id, actor_name = (None, "system") if system or g.get("user") is None else (g.user["id"], g.user["username"])
        get_db().execute(
            "INSERT INTO audit_log (actor_id, actor_name, action, target_type, target_id, target_label, detail, "
            "created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (actor_id, actor_name, action, target_type, str(target_id), str(label)[:200],
             str(detail)[:500], now_str()))
    except sqlite3.Error:
        app.logger.exception("could not write audit log entry %s", action)
    if not system:  # one timeline for everything: the Events page shows admin actions beside logins and failures
        by = g.user["username"] if g.get("user") is not None else "?"
        about_user = target_type == "user" and str(target_id).isdigit()
        log_event("admin_action", user_id=int(target_id) if about_user else None,
                  username=str(label)[:40] if about_user else None,
                  detail=f"{AUDIT_ACTIONS[action]} by {by}" + (f" · {label}" if label and not about_user else "")
                  + (f" · {detail}" if detail else ""))


def market_label(db, mid):
    row = db.execute("SELECT question FROM markets WHERE id = ?", (mid,)).fetchone()
    return row["question"] if row else f"Market #{mid}"


def throttled(view):
    """For expensive pages anyone can load: answer 429 instead of doing the work when one account (or, logged out,
    one IP) asks too often."""
    @wraps(view)
    def wrapped(*args, **kwargs):
        if g.user is not None:
            key, (limit, window) = ("heavy-user", g.user["id"]), HEAVY_PAGE_LIMITS["user"]
        else:
            key, (limit, window) = ("heavy-ip", request.remote_addr), HEAVY_PAGE_LIMITS["ip"]
        if rate_limited(key, limit, window):
            log_event("page_throttled", detail=f"{request.method} {request.path}")
            return "Too many requests. Wait a minute and try again.", 429, {"Retry-After": str(window)}
        return view(*args, **kwargs)
    return wrapped


def admin_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if g.user is None or not g.user["is_admin"]:
            log_event("admin_denied", detail=f"{request.method} {request.path}")
            abort(403)
        return view(*args, **kwargs)
    return wrapped


@app.context_processor
def inject_globals():
    can_bonus = bool(g.user) and g.user["last_bonus"] != date.today().isoformat()
    has_active_shift = bool(g.user and get_db().execute(
        "SELECT 1 FROM job_shifts WHERE user_id = ? AND status = 'active' LIMIT 1", (g.user["id"],)
    ).fetchone())
    pending = 0
    if g.user and g.user["is_admin"]:
        pending = get_db().execute("SELECT COUNT(*) FROM proposals WHERE status = 'pending'").fetchone()[0]
    loan_alerts = 0
    if g.user:  # offers made to you, loans of yours that are overdue, and loans you made that are in default
        grace_cutoff = (datetime.now() - timedelta(days=LOAN_GRACE_DAYS)).strftime("%Y-%m-%d %H:%M:%S")
        loan_alerts = get_db().execute(
            "SELECT COUNT(*) FROM loans WHERE (status = 'offered' AND borrower_id = ?) "
            "OR (status = 'active' AND borrower_id = ? AND due_at <= ?) "
            "OR (status = 'active' AND lender_id = ? AND due_at <= ?)",
            (g.user["id"], g.user["id"], now_str(), g.user["id"], grace_cutoff)).fetchone()[0]
    promo = None
    if black_friday_active():
        promo = {"progress": black_friday_progress(get_db(), g.user) if g.user else None}
    return {"csrf_token": csrf_token, "user": g.user, "can_bonus": can_bonus, "has_active_shift": has_active_shift,
            "pending_proposals": pending,
            "stale_code": stale_code_notice() if g.user and g.user["is_admin"] else None,
            "my_job": current_job(get_db(), g.user["id"]) if g.user else None,
            "RUNNING_COMMIT": RUNNING_COMMIT, "ASSET_VERSION": ASSET_VERSION,
            "promo": promo, "BLACK_FRIDAY_BONUS": BLACK_FRIDAY_BONUS, "PROMO_MIN_BET": PROMO_MIN_BET,
            "loan_alerts": loan_alerts,
            "SCHOOL_TZ": os.environ.get("TZ", "America/New_York"),
            "announcement": get_setting(get_db(), "announcement"),
            "lottery_banner": get_setting(get_db(), "lottery_banner"),
            "big_win_banner": active_big_win_banner(get_db()),
            "winter_theme_on": winter_theme_enabled(get_db()),
            "casino_on": casino_enabled(get_db()),
            "brackets_on": get_db().execute("SELECT 1 FROM brackets WHERE status = 'open' LIMIT 1").fetchone() is not None,
            "celebrate": session.pop("celebrate", None),
            "owner_id": g.get("owner_id"), "is_owner": is_owner(),
            "CURRENCY": CURRENCY, "DAILY_BONUS": DAILY_BONUS, "CATEGORIES": CATEGORIES,
            "DISPUTE_HOURS": DISPUTE_HOURS, "CREATION_FEE": CREATION_FEE, "ENTRY_FEE": ENTRY_FEE,
            "CREATOR_MIN_BET": CREATOR_MIN_BET, "LATE_FEE_RATE": LATE_FEE_RATE,
            "LATE_SNIPE_RATE": LATE_SNIPE_RATE, "LOAN_LATE_FEE": LOAN_LATE_FEE,
            "LINE_STEP_PRESETS": LINE_STEP_PRESETS, "DEFAULT_LINE_STEP": DEFAULT_LINE_STEP,
            "user_avatar_key": g.user["profile_avatar"] if g.user and "profile_avatar" in g.user.keys() else "",
            "user_title_label": title_label(g.user["profile_title"]) if g.user and "profile_title" in g.user.keys() else "",
            "user_name_color": name_color_class(g.user["profile_name_color"]) if g.user and "profile_name_color" in g.user.keys() else ""}


@app.template_filter("ts")
def ts_filter(t):
    """Epoch seconds (the security tables) as the site's usual date text, which `when` and `ago` then format."""
    try:
        return datetime.fromtimestamp(float(t)).strftime("%Y-%m-%d %H:%M:%S")
    except (TypeError, ValueError, OSError, OverflowError):
        return ""


@app.template_filter("slug")
def slug_filter(text):
    """'Very poor' -> 'very-poor', for CSS classes."""
    return str(text or "").lower().replace(" ", "-")


@app.template_filter("money")
def money_filter(x):
    return f"{x:,.2f}"


@app.template_filter("signed_money")
def signed_money_filter(x):
    """+Ⓜ12.00 / −Ⓜ3.50 (a real minus sign)."""
    return f"{'+' if x >= 0 else '−'}Ⓜ{abs(x):,.2f}"


@app.template_filter("cents_label")
def cents_label_filter(p):
    """A 0-1 price as cents: 0.42 -> 42¢."""
    return f"{round(p * 100):.0f}¢"


@app.template_filter("pct")
def pct_filter(p):
    v = p * 100
    if 0 < v < 1:
        return "<1%"
    if 99 < v < 100:
        return ">99%"
    return f"{v:.0f}%"


@app.template_filter("when")
def when_filter(s):
    dt = parse_dt(s)
    hour = dt.strftime("%I").lstrip("0") or "12"
    return f"{dt.strftime('%b')} {dt.day}, {dt.year} {hour}:{dt.strftime('%M %p')}"


@app.template_filter("ago")
def ago_filter(s):
    secs = (datetime.now() - parse_dt(s)).total_seconds()
    if secs < 60:
        return "just now"
    for unit, size in (("d", 86400), ("h", 3600), ("m", 60)):
        if secs >= size:
            return f"{int(secs // size)}{unit} ago"


@app.template_filter("until")
def until_filter(s):
    secs = (parse_dt(s) - datetime.now()).total_seconds()
    if secs <= 0:
        return "closed"
    for unit, size in (("d", 86400), ("h", 3600), ("m", 60)):
        if secs >= size:
            return f"{int(secs // size)}{unit} left"
    return "<1m left"


# ---------------------------------------------------------------- security headers

@app.template_global()
def csp_nonce():
    """A per-request random value. Inline <script> tags carry it, and the CSP only runs scripts that do."""
    if "csp_nonce" not in g:
        g.csp_nonce = secrets.token_urlsafe(16)
    return g.csp_nonce


# Google Fonts is the only outside origin the pages use. Styles allow 'unsafe-inline' because templates and
# app.js use style="" attributes; scripts don't.
# Cloudflare Turnstile (the "verify you're human" box on sign-up) loads its script and frame from this origin.
TURNSTILE_ORIGIN = "https://challenges.cloudflare.com"
CSP = ("default-src 'self'; script-src 'self' 'nonce-{nonce}' " + TURNSTILE_ORIGIN + "; frame-src " + TURNSTILE_ORIGIN + "; "
       "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; font-src 'self' https://fonts.gstatic.com; "
       "img-src 'self' data:; connect-src 'self'; manifest-src 'self'; worker-src 'self'; object-src 'none'; "
       "base-uri 'self'; form-action 'self'; frame-ancestors 'none'")


@app.after_request
def security_headers(resp):
    h = resp.headers
    h.setdefault("X-Content-Type-Options", "nosniff")
    h.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    h.setdefault("X-Frame-Options", "DENY")  # no framing, so nobody can trick clicks onto Buy buttons
    h.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
    h.setdefault("Cross-Origin-Opener-Policy", "same-origin")
    if PRODUCTION:
        h.setdefault("Strict-Transport-Security", "max-age=31536000")
    if resp.mimetype == "text/html":
        h["Content-Security-Policy"] = CSP.format(nonce=csp_nonce())
        # personal pages (balances, admin screens, one-time passwords) aren't kept in the browser's cache
        if g.get("user") is not None and "Cache-Control" not in h:
            h["Cache-Control"] = "no-store"
    return resp


COMPRESSIBLE = {"text/html", "text/css", "text/javascript", "application/javascript", "application/json",
                "application/manifest+json", "image/svg+xml", "text/plain"}
_gzipped_static = {}  # (path, etag) -> gzipped bytes; static files only change on a deploy


@app.after_request
def compress_and_cache(resp):
    """Gzip text responses (pages shrink to about a sixth, which matters on school wifi and phones) and let browsers
    keep versioned static files for a year: their URL changes with every deploy (asset())."""
    if request.endpoint == "static" and request.args.get("v") == ASSET_VERSION and resp.status_code in (200, 304):
        resp.headers["Cache-Control"] = "public, max-age=31536000, immutable"
    if resp.mimetype not in COMPRESSIBLE:
        return resp
    resp.vary.add("Accept-Encoding")
    if (resp.status_code != 200 or "Content-Encoding" in resp.headers or request.method == "HEAD"
            or "gzip" not in request.headers.get("Accept-Encoding", "").lower()):
        return resp
    if resp.direct_passthrough or resp.is_streamed:
        if request.endpoint != "static":
            return resp  # a streamed download: leave it alone
        key = (request.path, resp.headers.get("ETag"))
        data = _gzipped_static.get(key)
        resp.direct_passthrough = False
        if data is None:
            data = gzip.compress(resp.get_data(), compresslevel=9)
            if len(_gzipped_static) < 200:
                _gzipped_static[key] = data
        else:
            resp.close()
    else:
        body = resp.get_data()
        if len(body) < 1024:
            return resp
        data = gzip.compress(body, compresslevel=6)
    resp.set_data(data)
    resp.headers["Content-Encoding"] = "gzip"
    etag = resp.headers.get("ETag")
    if etag and not etag.startswith("W/"):
        resp.headers["ETag"] = "W/" + etag  # the gzipped bytes differ from the plain file's
    return resp


# ---------------------------------------------------------------- installable app (PWA)

def _asset_version():
    """A short hash of everything in static/. Static URLs carry it (?v=...), so a deploy gives every file a new URL
    and the service worker, which caches static files forever, picks up the new copies."""
    digest = hashlib.sha256()
    static_dir = os.path.join(BASE_DIR, "static")
    for root, _dirs, files in sorted(os.walk(static_dir)):
        for name in sorted(files):
            with open(os.path.join(root, name), "rb") as f:
                digest.update(name.encode() + f.read())
    return digest.hexdigest()[:10]


ASSET_VERSION = _asset_version()


def git_commit():
    """The commit the files on disk are at (short hash), read straight from .git; '' if it can't be read."""
    git = os.path.join(BASE_DIR, ".git")
    try:
        with open(os.path.join(git, "HEAD")) as f:
            head = f.read().strip()
        if not head.startswith("ref: "):
            return head[:7]
        ref = head[5:]
        if os.path.exists(os.path.join(git, ref)):
            with open(os.path.join(git, ref)) as f:
                return f.read().strip()[:7]
        with open(os.path.join(git, "packed-refs")) as f:
            for line in f:
                if line.strip().endswith(" " + ref):
                    return line.split()[0][:7]
    except OSError:
        pass
    return ""


# The commit this process started on. After a `git pull` the files on disk move ahead, but the running web app keeps
# the old code until it's reloaded; admins get a banner saying so (stale_code_notice).
RUNNING_COMMIT = git_commit()
STARTED_AT = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
_disk_commit = {"at": 0.0, "value": RUNNING_COMMIT}


def stale_code_notice():
    """(running, on disk) when the files on disk are newer than the running code, else None. Checked every 30 s."""
    if time.time() - _disk_commit["at"] > 30:
        _disk_commit.update(at=time.time(), value=git_commit())
    disk = _disk_commit["value"]
    return (RUNNING_COMMIT, disk) if RUNNING_COMMIT and disk and disk != RUNNING_COMMIT else None
# cached by the service worker when it installs, so the offline page has its styles and icon
PRECACHE_ASSETS = ["style.css", "app.js", "icons/icon-192.png", "icons/favicon-32.png"]


@app.template_global()
def asset(filename):
    return url_for("static", filename=filename, v=ASSET_VERSION)


@app.route("/manifest.webmanifest")
def manifest():
    icon = lambda f, size, purpose="any": {"src": asset(f"icons/{f}"), "sizes": size, "type": "image/png",
                                           "purpose": purpose}
    data = {
        "name": "MAMS Prediction Market",
        "short_name": "MAMS Markets",
        "description": f"Trade {CURRENCY} on what happens next at Mass Academy.",
        "id": "/",
        "start_url": "/?source=app",
        "scope": "/",
        "display": "standalone",
        "orientation": "portrait-primary",
        "background_color": "#f4f5f6",
        "theme_color": "#ffffff",
        "categories": ["education", "games"],
        "icons": [icon("icon-192.png", "192x192"), icon("icon-512.png", "512x512"),
                  icon("maskable-512.png", "512x512", "maskable")],
        "shortcuts": [
            {"name": "Markets", "url": "/", "icons": [icon("icon-192.png", "192x192")]},
            {"name": "Portfolio", "url": "/portfolio", "icons": [icon("icon-192.png", "192x192")]},
            {"name": "Leaderboard", "url": "/leaderboard", "icons": [icon("icon-192.png", "192x192")]},
        ],
    }
    resp = make_response(json.dumps(data))
    resp.headers["Content-Type"] = "application/manifest+json"
    resp.headers["Cache-Control"] = "no-cache"
    return resp


@app.route("/sw.js")
def service_worker():
    """Served from the site root so it can control every page. Its text includes ASSET_VERSION, so each deploy is a
    new service worker that installs itself and clears the old caches."""
    resp = make_response(render_template("sw.js", version=ASSET_VERSION, offline_url=url_for("offline"),
                                         precache=[asset(f) for f in PRECACHE_ASSETS]))
    resp.headers["Content-Type"] = "application/javascript; charset=utf-8"
    resp.headers["Cache-Control"] = "no-cache"
    return resp


@app.route("/offline")
def offline():
    """Shown by the service worker when a page can't load. It's cached, so it must not contain anything personal
    (no username, balance or form tokens): it doesn't extend base.html for that reason."""
    return render_template("offline.html")


# ---------------------------------------------------------------- routes: accounts

@app.route("/register", methods=["GET", "POST"])
def register():
    if request.method == "POST":
        username = request.form.get("username", "").strip()
        email = request.form.get("email", "").strip()
        password = request.form.get("password", "")
        if not USERNAME_RE.match(username):
            flash("Username must be 3–20 characters: letters, numbers, _ . -", "error")
        elif not EMAIL_RE.match(email) or security.normalize_email(email)[1] is None:
            flash("Enter a valid email address.", "error")
        elif problem := email_problem(get_db(), email, username=username):
            log_event("signup_refused_email", username=username, detail=f"{security.normalize_email(email)[1]}: {problem[:80]}")
            flash(problem, "error")
        elif not PASSWORD_MIN <= len(password) <= PASSWORD_MAX:
            flash(f"Password must be {PASSWORD_MIN}–{PASSWORD_MAX} characters.", "error")
        elif password != request.form.get("confirm", ""):
            flash("Passwords don't match.", "error")
        elif rate_limited(("register", request.remote_addr), 40, 3600) \
                or rate_limited(("register-device", g.device_id), 8, 3600):
            log_event("signup_rate_limited", username=username, detail="per IP or per device limit")
            flash("Too many new accounts from this network. Try again in a while.", "error")
        elif (captcha := turnstile_check(request.form.get("cf-turnstile-response", ""), request.remote_addr)) \
                in ("missing", "failed", "unreachable"):
            if captcha == "unreachable":
                log_event("captcha_unreachable", username=username,
                          detail="Cloudflare Turnstile couldn't be reached; sign-up rejected")
                flash("We couldn't run the “verify you're human” check just now. Try again in a minute.", "error")
            else:
                log_event("signup_captcha_failed", username=username, detail=captcha)
                flash("Please complete the “verify you're human” check and try again.", "error")
        else:
            db = get_db()
            first_user = db.execute("SELECT COUNT(*) FROM users").fetchone()[0] == 0
            # with MAMS_OWNER_EMAIL set, the owner's name only becomes admin once that email is confirmed
            is_admin = int((first_user and not OWNER_USERNAME)
                           or (username.lower() == OWNER_USERNAME.lower() and not OWNER_EMAIL)
                           or username.lower() in ADMIN_USERNAMES)
            try:
                db.execute("BEGIN IMMEDIATE")
                cur = db.execute(
                    "INSERT INTO users (username, password_hash, balance, is_admin, created_at) VALUES (?, ?, ?, ?, ?)",
                    (username, generate_password_hash(password), STARTING_BALANCE, is_admin, now_str()))
                log_activity(db, cur.lastrowid, "signup", STARTING_BALANCE, None, "Starting balance")
                db.execute("COMMIT")
            except sqlite3.IntegrityError:
                db.execute("ROLLBACK")
                flash("That username is taken.", "error")
            else:
                session.clear()
                session.permanent = True
                session["uid"] = cur.lastrowid
                session["gen"] = 0
                email = security.normalize_email(email)[0]  # tidied (lowercase domain); the code goes here
                flash(f"Welcome! You start with {STARTING_BALANCE:,.0f} {CURRENCY}."
                      + (" You're an admin, so you can create and resolve markets." if is_admin else "")
                      + " Confirm your email to start betting.", "success")
                wait = code_wait(cur.lastrowid, email)
                if wait:
                    # this address was just sent a code by another sign-up; still hold it for this account
                    db.execute("INSERT OR REPLACE INTO login_challenges (username, code_hash, expires_at, requested_at, "
                               "attempts, email) VALUES (?, '', 0, ?, 0, ?)", (username, time.time(), email))
                    flash(f"A code was just sent to {email}. Wait {wait} seconds, then ask for one below.", "error")
                else:
                    send_email_code(db, cur.lastrowid, username, email)
                log_event("signup_ok", user_id=cur.lastrowid, username=username,
                          detail=f"email {security.normalize_email(email)[1]}, human check: {captcha}")
                track(db, cur.lastrowid, username, "signup", request.form.get("fp", ""), extra={"captcha": captcha})
                return redirect(url_for("account_email"))
    return render_template("register.html", turnstile_key=TURNSTILE_SITE_KEY if turnstile_enabled() else "")


@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        name = request.form.get("username", "").strip()
        db = get_db()
        u = db.execute("SELECT * FROM users WHERE username = ?", (name,)).fetchone()
        known = u is not None and known_device(db, u["id"])
        lock = login_lockout(name, known)
        if lock:
            log_event("login_locked" if lock != "ip" else "login_rate_limited",
                      username=name if USERNAME_RE.match(name) else "", detail=LOGIN_LOCK_LOG[lock])
            flash(LOGIN_LOCK_MESSAGES[lock], "error")
            return render_template("login.html")
        # Unknown usernames still pay for a hash check, so response time doesn't reveal which accounts exist.
        ok = check_password_hash(u["password_hash"] if u else DUMMY_PASSWORD_HASH, request.form.get("password", ""))
        if u and ok:
            clear_login_failures(name)
            session.clear()
            session.permanent = True
            session["uid"] = u["id"]
            session["gen"] = u["session_gen"]
            db = get_db()
            log_event("login_ok", user=u)
            track(db, u["id"], u["username"], "login", request.form.get("fp", ""))
            return redirect(safe_path(request.args.get("next", ""), url_for("index")))
        record_login_failure(name, known)
        # An unknown name is only logged if it looks like a username (people sometimes paste a password into that box).
        log_event("login_failed" if u else "login_unknown_user", user=u,
                  username=None if u else (name if USERNAME_RE.match(name) else "(not a username)"),
                  detail="wrong password" if u else "no such account")
        if u:  # logged for admins, but never counted as a sighting: anyone can type someone else's username
            get_db().execute("INSERT INTO login_events (user_id, username, event, ip, ua, device_id, created_at) "
                             "VALUES (?, ?, 'login_fail', ?, ?, ?, ?)",
                             (u["id"], u["username"], (request.remote_addr or "")[:64],
                              request.headers.get("User-Agent", "")[:400], g.device_id, time.time()))
        flash("Wrong username or password.", "error")
    return render_template("login.html")


# ---------------------------------------------------------------- login lockouts
# Wrong passwords lock out the browser they come from, not the account, so nobody can lock someone else out by
# typing their username with bad passwords. A browser is recognised by its random, HttpOnly device cookie, which
# an attacker can't copy from someone else.
#   - A browser that has logged into this account before only has its own counter (LOGIN_DEVICE_LIMIT).
#   - Any other browser is limited per IP + username (LOGIN_PAIR_LIMIT). Dropping the cookie doesn't escape this.
#   - Across all IPs, one account takes at most LOGIN_ACCOUNT_LIMIT guesses from unrecognised browsers (a spread-out
#     guessing attack). Recognised browsers ignore this, so the real owner can still log in from their own device.
#   - LOGIN_IP_LIMIT attempts a minute from one IP (from unrecognised browsers) stops one machine hammering the
#     server. It's generous because a whole school shares one address, and recognised browsers skip it.
# A correct password clears that username's counters.
LOGIN_DEVICE_LIMIT = (10, 300)    # (attempts, seconds)
LOGIN_PAIR_LIMIT = (10, 300)
LOGIN_ACCOUNT_LIMIT = (30, 900)
LOGIN_IP_LIMIT = (120, 60)
LOGIN_FAIL_KINDS = ("login-fail-dev", "login-fail-pair", "login-fail-acct")
LOGIN_LOCK_MESSAGES = {
    "device": "Too many wrong passwords from this browser. Wait 5 minutes and try again.",
    "pair": "Too many wrong passwords for this account from this network. Wait 5 minutes and try again, or log in "
            "from a browser you've used for this account before.",
    "account": "Too many wrong passwords for this account recently. Wait 15 minutes, or log in from a browser "
               "you've used for this account before.",
    "ip": "Too many log-in attempts from this network. Wait a minute and try again.",
}
LOGIN_LOCK_LOG = {
    "device": "10 wrong passwords in 5 minutes from a browser this account has used",
    "pair": "10 wrong passwords in 5 minutes from this IP (new browser)",
    "account": "30 wrong passwords in 15 minutes from new browsers across all IPs",
    "ip": "over 120 attempts a minute from this IP (new browsers)",
}


def known_device(db, uid):
    """Has this browser (its device cookie) logged into, signed up for or confirmed the email of this account?"""
    did = g.get("device_id", "")
    return bool(did) and not g.get("new_device") and db.execute(
        "SELECT 1 FROM login_events WHERE user_id = ? AND device_id = ? AND event IN ('login', 'signup', 'verify') "
        "LIMIT 1", (uid, did)).fetchone() is not None


def _login_keys(name):
    name = name.lower()
    return {"device": ("login-fail-dev", g.get("device_id", ""), name),
            "pair": ("login-fail-pair", request.remote_addr, name),
            "account": ("login-fail-acct", name)}


def _recent_hits(key, window):
    return ratelimit.count(rate_db_path(), key, window)


def login_lockout(name, known):
    """Which lock, if any, stops this attempt: device | pair | account | ip | None."""
    keys = _login_keys(name)
    if known:
        return "device" if _recent_hits(keys["device"], LOGIN_DEVICE_LIMIT[1]) >= LOGIN_DEVICE_LIMIT[0] else None
    if rate_limited(("login-ip", request.remote_addr), *LOGIN_IP_LIMIT):
        return "ip"
    if _recent_hits(keys["pair"], LOGIN_PAIR_LIMIT[1]) >= LOGIN_PAIR_LIMIT[0]:
        return "pair"
    if _recent_hits(keys["account"], LOGIN_ACCOUNT_LIMIT[1]) >= LOGIN_ACCOUNT_LIMIT[0]:
        return "account"
    return None


def record_login_failure(name, known):
    keys = _login_keys(name)
    if known:  # the owner mistyping on their own device doesn't count towards locks that affect other browsers
        rate_limited(keys["device"], *LOGIN_DEVICE_LIMIT)
        return
    rate_limited(keys["pair"], *LOGIN_PAIR_LIMIT)
    rate_limited(keys["account"], *LOGIN_ACCOUNT_LIMIT)


def clear_login_failures(name):
    """Forget every wrong-password count for this username (after a correct password or a password reset)."""
    ratelimit.clear(rate_db_path(), LOGIN_FAIL_KINDS, name.lower())


DUMMY_PASSWORD_HASH = generate_password_hash(secrets.token_hex(16))
PASSWORD_MIN, PASSWORD_MAX = 6, 128


# Cloudflare Turnstile on the sign-up form, to stop bots making accounts. Off unless both keys are set (get them
# free at dash.cloudflare.com -> Turnstile -> Add widget, with your site's domain).
TURNSTILE_SITE_KEY = os.environ.get("MAMS_TURNSTILE_SITE_KEY", "").strip()
TURNSTILE_SECRET = os.environ.get("MAMS_TURNSTILE_SECRET", "").strip()
TURNSTILE_VERIFY_URL = TURNSTILE_ORIGIN + "/turnstile/v0/siteverify"


def turnstile_enabled():
    return bool(TURNSTILE_SITE_KEY and TURNSTILE_SECRET)


def turnstile_check(token, remote_ip):
    """Ask Cloudflare whether this sign-up's Turnstile token is genuine (each token works once). Returns
    'off' (not configured), 'missing' (no token sent), 'failed' (Cloudflare says no), 'ok', or 'unreachable'.
    Sign-up only goes ahead on 'off' or 'ok': when Cloudflare can't be reached the sign-up is rejected (and logged),
    so bots can't slip through during an outage."""
    if not turnstile_enabled():
        return "off"
    if not token:
        return "missing"
    data = urlencode({"secret": TURNSTILE_SECRET, "response": token, "remoteip": remote_ip or ""}).encode()
    try:
        with urllib.request.urlopen(urllib.request.Request(TURNSTILE_VERIFY_URL, data=data), timeout=10) as resp:
            body = json.loads(resp.read().decode())
        if not body.get("success"):
            current_app.logger.info("turnstile rejected a token: %s", ",".join(body.get("error-codes", [])) or "no reason")
        return "ok" if body.get("success") else "failed"
    except (OSError, ValueError, urllib.error.URLError):
        current_app.logger.exception("Couldn't reach Cloudflare Turnstile; rejecting this sign-up.")
        return "unreachable"


def turnstile_passed(token, remote_ip):
    """True only if the check passed or Turnstile is off."""
    return turnstile_check(token, remote_ip) in ("off", "ok")


EMAIL_TAKEN_MSG = "That email is already used by another account. If it's yours, log in to that account instead."


EMAIL_BLOCKED_MSG = ("That kind of email address isn't accepted (temporary or disposable inboxes aren't allowed). "
                     "Use your regular email address.")
EMAIL_USED_MSG = "That email has been used before and can't be used again. Ask an admin if you think that's a mistake."


def domain_lists(db):
    """The admin-edited extra blocked and shady email domains (merged with the bundled lists in security_data/)."""
    return (security.parse_domain_list(get_setting(db, "email_blocked")),
            security.parse_domain_list(get_setting(db, "email_shady")))


def email_problem(db, email, except_id=None, username=None):
    """Why this email can't be used by this account, or None if it can. The one place every rule about emails lives
    (sign-up, asking for a code, and confirming it all call it). The address is normalized first, so dots, +tags and
    alias domains (googlemail.com) can't be used to make a second account from one mailbox. It's refused if:
      - it's invalid, or from a disposable-inbox service;
      - another account confirmed it (or the same mailbox);
      - another sign-up asked for a code to it in the last EMAIL_CLAIM_HOURS and hasn't confirmed yet;
      - it was used by an account that has since been deleted (until an admin releases it), or by someone else."""
    display, canon = security.normalize_email(email)
    if not canon:
        return "Enter a valid email address."
    blocked, shady = domain_lists(db)
    if security.email_provider_class(canon, blocked, shady)[0] == "blocked":
        return EMAIL_BLOCKED_MSG
    except_id = -1 if except_id is None else except_id
    if db.execute("SELECT 1 FROM users WHERE id != ? AND email_verified = 1 "
                  "AND (email_canonical = ? OR email = ? COLLATE NOCASE) LIMIT 1", (except_id, canon, email)).fetchone():
        return EMAIL_TAKEN_MSG
    for r in db.execute("SELECT email FROM users WHERE id != ? AND email_verified = 1 AND email_canonical IS NULL "
                        "AND email IS NOT NULL", (except_id,)):  # confirmed before canonical emails were stored
        if security.normalize_email(r["email"])[1] == canon:
            return EMAIL_TAKEN_MSG
    since = time.time() - EMAIL_CLAIM_HOURS * 3600
    for c in db.execute("SELECT c.email FROM login_challenges c JOIN users u ON u.username = c.username "
                        "WHERE u.id != ? AND c.requested_at >= ? AND c.email IS NOT NULL", (except_id, since)):
        if security.normalize_email(c["email"])[1] == canon:
            return EMAIL_TAKEN_MSG
    row = db.execute("SELECT status, first_username FROM email_ledger WHERE canonical = ?", (canon,)).fetchone()
    if row and row["status"] == "deleted":
        return EMAIL_USED_MSG
    if row and row["status"] == "active" and (username or "").casefold() != row["first_username"].casefold():
        return EMAIL_TAKEN_MSG
    return None


def claim_email(db, canon, username):
    """Record that `username` now owns this (canonical) email. Call inside the transaction that confirms it."""
    db.execute(
        "INSERT INTO email_ledger (canonical, first_username, status, created_at) VALUES (?, ?, 'active', ?) "
        "ON CONFLICT(canonical) DO UPDATE SET status = 'active', first_username = "
        "CASE WHEN email_ledger.status = 'released' THEN excluded.first_username ELSE email_ledger.first_username END",
        (canon, username, time.time()))


def code_wait(user_id, email):
    """Seconds until this account may get another code, and until this address may be sent one (whichever is
    later). 0 means go ahead, and starts the next wait."""
    keys = [("email-code-minute", user_id), ("email-code-to", security.normalize_email(email)[1] or email.casefold())]
    now = time.time()
    left = LOGIN_CODE_RESEND_DELAY - (now - ratelimit.last(rate_db_path(), keys))
    if left > 0:
        return math.ceil(left)
    ratelimit.reset(rate_db_path(), keys, now)
    return 0


def send_email_code(db, user_id, username, email):
    """Email a 6-digit code to confirm `email` for this account. Returns True if it was sent."""
    code = f"{secrets.randbelow(1_000_000):06d}"
    started = time.time()
    try:
        how = send_login_code_email(email, code)
    except EmailError as e:
        log_event("email_send_failed", user_id=user_id, username=username, detail=f"to {email}: {e.reason}")
        flash("We couldn't send that email. Check the address and try again in a minute." if "recipient" in e.reason
              else "We couldn't send an email just now. Try again in a minute.", "error")
        return False
    except (OSError, RuntimeError, smtplib.SMTPException, ValueError) as e:
        current_app.logger.exception("Unable to send an email confirmation code.")
        log_event("email_send_failed", user_id=user_id, username=username, detail=f"to {email}: {type(e).__name__}")
        flash("We couldn't send an email just now. Check the address and try again in a minute.", "error")
        return False
    db.execute("INSERT OR REPLACE INTO login_challenges (username, code_hash, expires_at, requested_at, attempts, email) "
               "VALUES (?, ?, ?, ?, 0, ?)",
               (username, login_code_hash(username, code), time.time() + LOGIN_CODE_LIFETIME, time.time(), email))
    log_event("email_code_sent", user_id=user_id, username=username,
              detail=f"to {email} ({how or 'sent'}, {int((time.time() - started) * 1000)} ms total)")
    flash(f"We sent a 6-digit code to {email}. It expires in 10 minutes.", "success")
    return True


# ---------------------------------------------------------------- profile titles, avatars, name colors & achievements
# Lightweight cosmetic unlocks evaluated only on the Profile page and on save (never on / or /leaderboard).
# Leaderboard reads the saved `profile_title`, `profile_avatar`, and `profile_name_color` directly from `users`
# with zero extra queries.
# 16 Titles (4x4, zero defaults), 16 Vector Profile Pictures (4x4, only Initial is default),
# and 8 Name Colors (4x2, Default + 7 unlockables up to Invisible) — ZERO overlapping criteria!

PROFILE_TITLES = [
    # (key, label, color, requirement, achievement_key) — 16 titles (4x4), each with its own distinct color
    ("degenerate",    "Degenerate",      "c0",  "Play 100+ casino games and lose Ⓜ1,000+ net in the casino", "degenerate"),
    ("quant",         "Quant",           "c1",  "Lose money on 5+ resolved markets (still calls it alpha)", "quant"),
    ("lotto_win",     "Lucky Ticket",    "c2",  "Win 3+ weekly lottery prizes", "lotto_win"),
    ("lotto_jackpot", "Jackpot Winner",  "c3",  "Win the weekly lottery jackpot", "lotto_jackpot"),
    ("casino_1k",     "High Roller",     "c4",  "Win Ⓜ1,500+ on a single casino game", "casino_1k"),
    ("casino_25x",    "House Breaker",   "c5",  "Hit a 25×+ multiplier in the casino", "casino_25x"),
    ("underdog",      "Longshot Oracle", "c6",  "Win a market bought at under 10% odds", "underdog"),
    ("proposer_2",    "Market Maker",    "c7",  "Have 2+ proposed markets approved", "proposer_2"),
    ("trades_50",     "Day Trader",      "c8",  "Place 50+ market trades", "trades_50"),
    ("weekly_winner", "Weekly MVP",      "c9",  "Weekly Award: Biggest weekly winner on the leaderboard", "weekly_winner"),
    ("donor",         "Lottery Sponsor", "c10", "Lose Ⓜ2,500+ net in the casino", "donor"),
    ("broke",         "Down Bad",        "c11", "Drop below Ⓜ25 balance at any point", "broke"),
    ("debtor",        "Overleveraged",   "c12", "Borrow Ⓜ3,000+ total in loans", "debtor"),
    ("paper_hands",   "Paper Hands",     "c13", "Sell or cash out early 15+ times", "paper_hands"),
    ("contrarian",    "Contrarian",      "c14", "Place 15+ Against bets in multiple-choice markets", "contrarian"),
    ("streak_hunter", "Streak Hunter",   "c15", "Hit a 6+ streak in Hi-Lo or 7+ safe tiles in Mines", "streak_hunter"),
    ("employment",    "E*mployment",     "c16", "Complete 10+ job shifts across any career", "jobs_10"),
    ("md_quant",      "Managing Director", "c17", "Reach Rank 5 (Managing Director) in Wall Street Quant", "quant_r5"),
    ("chief_surgeon", "Chief of Surgery",  "c18", "Reach Rank 5 (Chief of Surgery) in Doctor / Surgeon", "doctor_r5"),
    ("welfare_queen", "Welfare Queen",   "c19", "Collect Welfare 10+ times", "welfare_10"),
    ("savant_20",     "20/20 Savant",    "savant", "Flawless 20/20 (100% accuracy) Quant shift at Managing Director", "quant_flawless_20"),
]

PROFILE_AVATARS = [
    # (key, label, requirement, achievement_key_or_None) — vector SVG avatars
    ("",               "Initial",               "Default", None),
    ("av_owl",         "MAMS Goat",             "Place 10+ market trades", "trades_10"),
    ("av_bull",        "Wall St Bull",          "Win 5+ resolved markets", "wins_5"),
    ("av_bolt",        "Lightning",             "Have 5+ limit orders fill", "limit_5"),
    ("av_2k",          "Stack",                 "Reach Ⓜ2,500 net worth", "nw_2k"),
    ("av_5k",          "Flame",                 "Reach Ⓜ5,000 net worth", "nw_5k"),
    ("av_10k",         "Whale",                 "Reach Ⓜ10,000 net worth", "nw_10k"),
    ("av_25k",         "Supreme STEM Overlord", "Reach Ⓜ25,000 net worth", "nw_25k"),
    ("av_50k",         "Predictor",             "Reach Ⓜ50,000 net worth", "nw_50k"),
    ("av_100k",        "D-Term Ready",          "Reach Ⓜ100,000 net worth", "nw_100k"),
    ("av_250k",        "One in a Krillion",     "Reach Ⓜ250,000 net worth", "nw_250k"),
    ("av_millionaire", "Millionaire",           "Reach a Ⓜ1,000,000 net worth", "nw_1m"),
    ("av_lotto_tix",   "Ticket Roll",           "Buy 25+ lottery tickets total", "lotto_tix_25"),
    ("av_casino_play", "Sleep Deprived",        "Play 75+ casino games", "casino_75"),
    ("av_proposer_5",  "Parthenon",             "Have 5+ proposed markets approved", "proposer_5"),
    ("av_comment",     "Clauder",               "Post 25+ market comments", "comments_25"),
    ("av_lender",      "Bank Vault",            "Lend Ⓜ2,500+ in repaid loans", "lent_2500"),
    ("av_bracket",     "Bracket King",          "Finish 1st place in a bracket", "bracket_1st"),
    ("weekly_loser",   "Biggest Loser",         "Weekly Award: Biggest weekly loser on the leaderboard", "weekly_loser"),
    ("weekly_degen",   "High Roller",           "Weekly Award: Biggest weekly degen (most casino + lotto spend)", "weekly_degen"),
    ("av_quant_desk",  "Jane Street",           "Earn Ⓜ350+ in a single Wall Street Quant shift", "quant_350"),
    ("av_doctor",      "Stethoscope",           "Complete 15+ flawless (0 Code Blue) Doctor ER shifts", "doctor_clean_15"),
    ("av_swe",         "Rubber Duck",           "Reach Rank 5 (L7 Principal) in Corporate SWE", "swe_r5"),
    ("av_savant_20",   "20/20 Legend",          "Flawless 20/20 (100% accuracy) Quant shift at Managing Director", "quant_flawless_20"),
]

PROFILE_NAME_COLORS = [
    # (key, label, css_class, requirement, achievement_key_or_None)
    ("",             "Default",          "",             "Default", None),
    ("nc_sky",       "Ice Blue",         "nc-sky",       "Trade in 5+ different markets", "mkts_5"),
    ("nc_emerald",   "Emerald",          "nc-emerald",   "Win Ⓜ2,500+ total in market payouts", "payouts_2500"),
    ("nc_crimson",   "Crimson",          "nc-crimson",   "Wager Ⓜ5,000+ total in the casino", "wager_5k"),
    ("nc_violet",    "Royal Violet",     "nc-violet",    "Place 10+ bets in Moving-Line markets", "ml_10"),
    ("nc_gold",      "Solid Gold",       "nc-gold",      "Hold a 750+ credit score", "credit_750"),
    ("nc_meltdown",  "Meltdown",         "nc-meltdown",  "Lose Ⓜ10,000+ in resolved markets, or drop under Ⓜ25 after holding Ⓜ10,000+", "meltdown"),
    ("nc_matrix",    "Matrix",           "nc-matrix",    "Score 5+ correct picks across brackets", "bracket_picks_5"),
    ("nc_sunset",    "Vaporwave",        "nc-sunset",    "Win 3+ markets bought under 20% odds and place 25+ Against bets", "vaporwave"),
    ("nc_holo",      "Holographic",      "nc-holo",      "Finish 1st in 2+ brackets, or win Ⓜ25,000+ in resolved markets", "holographic"),
    ("nc_executive", "C-Suite Platinum", "nc-exec",      "Reach Max Rank (Rank 5) in any career on Jobs", "any_career_r5"),
    ("nc_pip",       "On a PIP",         "nc-pip",       "Get fired / PIP'd (-3 XP) 3+ times across any jobs", "fired_3"),
    ("nc_savant",    "Quantum Gold",     "nc-savant",    "Flawless 20/20 (100% accuracy) Quant shift at Managing Director", "quant_flawless_20"),
    ("nc_rainbow",   "Prismatic",        "nc-rainbow",   "Unlock 10+ achievements total", "ach_10"),
    ("nc_invisible", "Invisible",        "nc-invisible", "Reach Ⓜ500,000 net worth or unlock 18+ achievements", "invisible_tier"),
]

_SECRET_TITLES = [
    ("secret_slots_777", "Jackpot Sevens", "crimson", "Secret: Hit 7️⃣ 7️⃣ 7️⃣ on Slots", "secret_slots_777"),
    ("secret_mines_10",  "Minesweeper",    "teal",    "Secret: Clear 10+ safe tiles in one Mines board", "secret_mines_10"),
]
_SECRET_AVATARS = [
    ("secret_plinko_edge", "Edge Walker",   "Secret: Hit an outer edge (30×) on High-risk Plinko", "secret_plinko_edge"),
    ("secret_tower_top",   "Tower Climber", "Secret: Reach row 8 (the top) in Tower", "secret_tower_top"),
]
_SECRET_NAME_COLORS = []

_TITLE_BY_KEY = {k: (lbl, col, req, ach) for k, lbl, col, req, ach in (PROFILE_TITLES + _SECRET_TITLES)}
_AVATAR_BY_KEY = {k: (lbl, req, ach) for k, lbl, req, ach in (PROFILE_AVATARS + _SECRET_AVATARS)}
_NAME_COLOR_BY_KEY = {k: (lbl, cls, req, ach) for k, lbl, cls, req, ach in (PROFILE_NAME_COLORS + _SECRET_NAME_COLORS)}


def title_info(key):
    """Returns (label, color, requirement) for a saved title key, or ('', '', '') when unset."""
    item = _TITLE_BY_KEY.get(key or "")
    return (item[0], item[1], item[2]) if item else ("", "", "")


def title_label(key):
    return title_info(key)[0]


def name_color_class(key):
    item = _NAME_COLOR_BY_KEY.get(key or "")
    return item[1] if item else ""


def unlocked_achievements_with_progress(db, user_id):
    """Compute (unlocked_set, progress_dict) for `user_id` using fast indexed queries."""
    got = set()
    prog = {}
    worth = net_worths(db).get(user_id, 0.0)
    u_bal = float(db.execute("SELECT balance FROM users WHERE id = ?", (user_id,)).fetchone()["balance"])
    act_row = db.execute(
        "SELECT COALESCE(MAX(balance_after), 0) AS hi, MIN(balance_after) AS lo, "
        "COALESCE(SUM(CASE WHEN kind = 'payout' THEN amount ELSE 0 END), 0) AS total_payouts "
        "FROM activity WHERE user_id = ?",
        (user_id,),
    ).fetchone()
    peak = max(worth, u_bal, float(act_row["hi"] or 0.0))
    for thresh, key in ((2500, "nw_2k"), (5000, "nw_5k"), (10000, "nw_10k"),
                        (25000, "nw_25k"), (50000, "nw_50k"), (100000, "nw_100k"),
                        (250000, "nw_250k"), (1000000, "nw_1m")):
        prog[key] = f"Peak: Ⓜ{peak:,.0f} / Ⓜ{thresh:,.0f}"
        if peak >= thresh - EPS:
            got.add(key)
    if u_bal < 25.0 - EPS or (act_row["lo"] is not None and float(act_row["lo"]) < 25.0 - EPS):
        got.add("broke")
    if float(act_row["total_payouts"] or 0.0) >= 2500.0 - EPS:
        got.add("payouts_2500")

    lotto = db.execute(
        "SELECT COUNT(*) AS n_tix, "
        "COALESCE(SUM(CASE WHEN payout > 0 THEN 1 ELSE 0 END), 0) AS n_wins, "
        "COALESCE(MAX(CASE WHEN tier = 'jackpot' THEN 1 ELSE 0 END), 0) AS hit_j "
        "FROM lottery_tickets WHERE user_id = ?", (user_id,)
    ).fetchone()
    if lotto["n_tix"] >= 25:
        got.add("lotto_tix_25")
    if lotto["n_wins"] >= 3:
        got.add("lotto_win")
    if lotto["hit_j"]:
        got.add("lotto_jackpot")

    cas = db.execute(
        "SELECT COUNT(*) AS n_games, COALESCE(SUM(bet), 0) AS total_wager, "
        "COALESCE(SUM(bet - payout), 0) AS net_loss, "
        "COALESCE(MAX(payout), 0) AS max_pay, "
        "COALESCE(MAX(CASE WHEN bet > 0 THEN payout / bet ELSE 0 END), 0) AS max_mult "
        "FROM casino_games WHERE user_id = ? AND status = 'done'", (user_id,)
    ).fetchone()
    if cas["n_games"] >= 75:
        got.add("casino_75")
    if cas["total_wager"] >= 5000.0 - EPS:
        got.add("wager_5k")
    if cas["max_pay"] >= 1500.0 - EPS:
        got.add("casino_1k")
    if cas["max_mult"] >= 25.0 - 1e-6:
        got.add("casino_25x")
    if cas["net_loss"] >= 2500.0 - EPS:
        got.add("donor")
    if cas["n_games"] >= 100 and cas["net_loss"] >= 1000.0 - EPS:
        got.add("degenerate")

    for cg in db.execute(
        "SELECT game, bet, payout, state FROM casino_games WHERE user_id = ? AND status = 'done' AND result = 'win'",
        (user_id,),
    ).fetchall():
        try:
            st = json.loads(cg["state"])
            if cg["game"] == "hilo" and st.get("streak", 0) >= 6:
                got.add("streak_hunter")
            elif cg["game"] == "mines":
                n_rev = len(st.get("revealed", []))
                if n_rev >= 7:
                    got.add("streak_hunter")
                if n_rev >= 10:
                    got.add("secret_mines_10")
            elif cg["game"] == "slots" and cg["bet"] > 0 and cg["payout"] >= cg["bet"] * 250 - EPS:
                got.add("secret_slots_777")
            elif cg["game"] == "plinko" and cg["bet"] > 0 and cg["payout"] >= cg["bet"] * 30 - EPS:
                got.add("secret_plinko_edge")
            elif cg["game"] == "tower" and st.get("row", 0) >= casino.TOWER_ROWS:
                got.add("secret_tower_top")
        except ValueError:
            pass

    # Underdog win: won a resolved market where average buy price (cost / shares) was strictly under 10%
    underdog = db.execute(
        "SELECT 1 FROM positions p JOIN outcomes o ON o.id = p.outcome_id JOIN markets m ON m.id = o.market_id "
        "WHERE p.user_id = ? AND m.status = 'resolved' AND p.shares > 1e-6 AND (p.cost / p.shares) < 0.10 "
        "AND ((COALESCE(p.side, 'for') = 'for' AND p.outcome_id = m.resolved_outcome_id) "
        "  OR (p.side = 'against' AND p.outcome_id != m.resolved_outcome_id)) LIMIT 1",
        (user_id,),
    ).fetchone()
    if underdog:
        got.add("underdog")

    # Market wins & losses
    won_mkts = db.execute(
        "SELECT COUNT(DISTINCT market_id) FROM activity WHERE user_id = ? AND kind = 'payout' AND market_id IS NOT NULL",
        (user_id,),
    ).fetchone()[0]
    if won_mkts >= 5:
        got.add("wins_5")
    lost_mkts = db.execute(
        "SELECT COUNT(DISTINCT market_id) FROM activity WHERE user_id = ? AND kind = 'loss'", (user_id,)
    ).fetchone()[0]
    if lost_mkts >= 5:
        got.add("quant")

    props = db.execute(
        "SELECT COUNT(*) FROM proposals WHERE user_id = ? AND status = 'approved'", (user_id,)
    ).fetchone()[0]
    if props >= 2:
        got.add("proposer_2")
    if props >= 5:
        got.add("proposer_5")

    tr = db.execute(
        "SELECT COUNT(*) AS n_all, COUNT(DISTINCT market_id) AS n_mkts, "
        "COALESCE(SUM(CASE WHEN shares < 0 THEN 1 ELSE 0 END), 0) AS n_sell, "
        "COALESCE(SUM(CASE WHEN side = 'against' AND shares > 0 THEN 1 ELSE 0 END), 0) AS n_against, "
        "COALESCE(SUM(CASE WHEN via = 'limit' THEN 1 ELSE 0 END), 0) AS n_limit "
        "FROM trades WHERE user_id = ?", (user_id,)
    ).fetchone()
    if tr["n_all"] >= 10:
        got.add("trades_10")
    if tr["n_all"] >= 50:
        got.add("trades_50")
    if tr["n_mkts"] >= 5:
        got.add("mkts_5")
    if tr["n_sell"] >= 15:
        got.add("paper_hands")
    if tr["n_against"] >= 15:
        got.add("contrarian")
    if tr["n_limit"] >= 5:
        got.add("limit_5")

    if db.execute("SELECT COUNT(*) FROM line_bets WHERE user_id = ?", (user_id,)).fetchone()[0] >= 10:
        got.add("ml_10")

    lender_row = db.execute(
        "SELECT COUNT(*) AS n, COALESCE(SUM(principal), 0) AS total FROM loans WHERE lender_id = ? AND status = 'repaid'",
        (user_id,),
    ).fetchone()
    if lender_row["total"] >= 2500.0 - EPS:
        got.add("lent_2500")

    # Bracket achievements (Best Bracket 1st place, 2+ 1st places for Holographic, & 5+ correct picks for Matrix)
    bracket_wins = db.execute("SELECT COUNT(*) FROM bracket_entries WHERE user_id = ? AND place = 1", (user_id,)).fetchone()[0]
    if bracket_wins >= 1:
        got.add("bracket_1st")
    if (db.execute("SELECT COALESCE(SUM(correct), 0) FROM bracket_entries WHERE user_id = ?", (user_id,)).fetchone()[0] or 0) >= 5:
        got.add("bracket_picks_5")

    # Meltdown: lose Ⓜ10,000+ across resolved markets, OR drop below Ⓜ25 after peaking at Ⓜ10,000+
    mkt_loss = db.execute(
        "SELECT COALESCE(SUM(p.cost), 0) FROM positions p JOIN outcomes o ON o.id = p.outcome_id "
        "JOIN markets m ON m.id = o.market_id WHERE p.user_id = ? AND m.status = 'resolved' "
        "AND ((p.side = 'for' AND o.id != m.resolved_outcome_id) OR (p.side = 'against' AND o.id = m.resolved_outcome_id))",
        (user_id,),
    ).fetchone()[0] or 0.0
    ml_loss = db.execute(
        "SELECT COALESCE(SUM(stake), 0) FROM line_bets WHERE user_id = ? AND status = 'lost'",
        (user_id,),
    ).fetchone()[0] or 0.0
    if (mkt_loss + ml_loss >= 10000.0 - EPS) or (peak >= 10000.0 - EPS and "broke" in got):
        got.add("meltdown")

    # Vaporwave: win 3+ resolved markets bought under 20% odds AND place 25+ Against bets
    underdogs_20 = db.execute(
        "SELECT COUNT(DISTINCT m.id) FROM positions p JOIN outcomes o ON o.id = p.outcome_id "
        "JOIN markets m ON m.id = o.market_id "
        "WHERE p.user_id = ? AND m.status = 'resolved' AND p.shares > 1e-6 AND (p.cost / p.shares) < 0.20 "
        "AND ((COALESCE(p.side, 'for') = 'for' AND p.outcome_id = m.resolved_outcome_id) "
        "  OR (p.side = 'against' AND p.outcome_id != m.resolved_outcome_id))",
        (user_id,),
    ).fetchone()[0]
    if underdogs_20 >= 3 and tr["n_against"] >= 25:
        got.add("vaporwave")

    # Holographic: finish 1st in 2+ brackets OR win Ⓜ25,000+ in resolved markets
    if bracket_wins >= 2 or float(act_row["total_payouts"] or 0.0) >= 25000.0 - EPS:
        got.add("holographic")

    borrowed = db.execute(
        "SELECT COALESCE(SUM(principal), 0) FROM loans WHERE borrower_id = ? AND status IN ('active', 'repaid')",
        (user_id,),
    ).fetchone()[0]
    if borrowed >= 3000.0 - EPS:
        got.add("debtor")

    if db.execute("SELECT COUNT(*) FROM comments WHERE user_id = ?", (user_id,)).fetchone()[0] >= 25:
        got.add("comments_25")

    cred = db.execute("SELECT score FROM user_credit WHERE user_id = ?", (user_id,)).fetchone()
    if cred and cred["score"] is not None and cred["score"] >= 750:
        got.add("credit_750")

    # Persisted + live weekly leaderboard awards (Weekly MVP title, Biggest Loser / High Roller PFPs)
    for row in db.execute("SELECT award_key FROM user_weekly_awards WHERE user_id = ?", (user_id,)):
        got.add(row["award_key"])

    # Job & Career achievements
    car_rows = {r["career"]: r for r in db.execute("SELECT * FROM user_careers WHERE user_id = ?", (user_id,))}
    total_job_shifts = sum(int(r["total_shifts"]) for r in car_rows.values())
    total_firings = sum(int(r["firings"]) for r in car_rows.values())
    q_xp = int(car_rows["quant"]["xp"]) if "quant" in car_rows else 0
    d_xp = int(car_rows["doctor"]["xp"]) if "doctor" in car_rows else 0
    s_xp = int(car_rows["swe"]["xp"]) if "swe" in car_rows else 0
    d_clean = int(car_rows["doctor"]["clean_shifts"]) if "doctor" in car_rows else 0
    q_rank = jobs.rank_for_xp("quant", q_xp)[0]["rank"]
    d_rank = jobs.rank_for_xp("doctor", d_xp)[0]["rank"]
    s_rank = jobs.rank_for_xp("swe", s_xp)[0]["rank"]
    welfare_cnt = db.execute(
        "SELECT COUNT(*) FROM job_shifts WHERE user_id = ? AND career = 'welfare' AND status = 'done'", (user_id,)
    ).fetchone()[0]
    best_quant_pay = float(db.execute(
        "SELECT COALESCE(MAX(payout), 0) FROM job_shifts WHERE user_id = ? AND career = 'quant' AND status = 'done'",
        (user_id,),
    ).fetchone()[0] or 0.0)
    if total_job_shifts >= 10:
        got.add("jobs_10")
    if q_rank >= 5:
        got.add("quant_r5")
    if d_rank >= 5:
        got.add("doctor_r5")
    if s_rank >= 5:
        got.add("swe_r5")
    if max(q_rank, d_rank, s_rank) >= 5:
        got.add("any_career_r5")
    if welfare_cnt >= 10:
        got.add("welfare_10")
    if best_quant_pay >= 350.0 - EPS:
        got.add("quant_350")
    if d_clean >= 15:
        got.add("doctor_clean_15")
    if total_firings >= 3:
        got.add("fired_3")
    flawless_md_cnt = db.execute(
        "SELECT COUNT(*) FROM job_shifts WHERE user_id = ? AND career = 'quant' AND outcome = 'flawless_md' AND status = 'done'",
        (user_id,),
    ).fetchone()[0]
    if flawless_md_cnt >= 1:
        got.add("quant_flawless_20")

    # Meta achievements (evaluated after all base achievements)
    base_count = len(got)
    if base_count >= 10:
        got.add("ach_10")
    if peak >= 500000.0 - EPS or base_count >= 18:
        got.add("invisible_tier")

    # Populate hover stat progress for every achievement
    lo_bal = min(u_bal, float(act_row["lo"])) if act_row["lo"] is not None else u_bal
    total_pay = float(act_row["total_payouts"] or 0.0)
    ml_cnt = db.execute("SELECT COUNT(*) FROM line_bets WHERE user_id = ?", (user_id,)).fetchone()[0]
    comm_cnt = db.execute("SELECT COUNT(*) FROM comments WHERE user_id = ?", (user_id,)).fetchone()[0]
    cred_s = int(cred["score"]) if (cred and cred["score"] is not None) else 0
    b_picks = int(db.execute("SELECT COALESCE(SUM(correct), 0) FROM bracket_entries WHERE user_id = ?", (user_id,)).fetchone()[0] or 0)
    prog.update({
        "broke": f"Lowest balance: Ⓜ{lo_bal:,.2f} (need < Ⓜ25)",
        "payouts_2500": f"Market payouts: Ⓜ{total_pay:,.0f} / Ⓜ2,500",
        "lotto_tix_25": f"Tickets bought: {lotto['n_tix']} / 25",
        "lotto_win": f"Lottery wins: {lotto['n_wins']} / 3",
        "lotto_jackpot": "Jackpot won!" if lotto["hit_j"] else "0 / 1 jackpot",
        "casino_75": f"Casino games: {cas['n_games']} / 75",
        "wager_5k": f"Casino wagered: Ⓜ{cas['total_wager']:,.0f} / Ⓜ5,000",
        "casino_1k": f"Best payout: Ⓜ{cas['max_pay']:,.0f} / Ⓜ1,500",
        "casino_25x": f"Best multiplier: {cas['max_mult']:.1f}× / 25×",
        "donor": f"Net casino loss: Ⓜ{max(0.0, cas['net_loss']):,.0f} / Ⓜ2,500",
        "degenerate": f"{cas['n_games']}/100 games · Ⓜ{max(0.0, cas['net_loss']):,.0f}/Ⓜ1,000 net loss",
        "underdog": "Unlocked!" if "underdog" in got else "0 / 1 win under 10% odds",
        "wins_5": f"Markets won: {won_mkts} / 5",
        "quant": f"Markets lost: {lost_mkts} / 5",
        "proposer_2": f"Approved proposals: {props} / 2",
        "proposer_5": f"Approved proposals: {props} / 5",
        "trades_10": f"Market trades: {tr['n_all']} / 10",
        "trades_50": f"Market trades: {tr['n_all']} / 50",
        "mkts_5": f"Unique markets traded: {tr['n_mkts']} / 5",
        "paper_hands": f"Early sells: {tr['n_sell']} / 15",
        "contrarian": f"Against bets: {tr['n_against']} / 15",
        "limit_5": f"Limit fills: {tr['n_limit']} / 5",
        "ml_10": f"Moving-Line bets: {ml_cnt} / 10",
        "lent_2500": f"Repaid loans lent: Ⓜ{lender_row['total']:,.0f} / Ⓜ2,500",
        "debtor": f"Total borrowed: Ⓜ{borrowed:,.0f} / Ⓜ3,000",
        "comments_25": f"Comments posted: {comm_cnt} / 25",
        "credit_750": f"Credit score: {cred_s} / 750",
        "bracket_1st": f"1st-place brackets: {bracket_wins} / 1",
        "bracket_picks_5": f"Correct bracket picks: {b_picks} / 5",
        "meltdown": f"Market losses: Ⓜ{mkt_loss + ml_loss:,.0f} / Ⓜ10,000 (peak Ⓜ{peak:,.0f})",
        "vaporwave": f"{underdogs_20}/3 under-20% wins · {tr['n_against']}/25 Against bets",
        "holographic": f"{bracket_wins}/2 1st-place brackets · Ⓜ{total_pay:,.0f}/Ⓜ25,000 payouts",
        "streak_hunter": "Unlocked!" if "streak_hunter" in got else "Need 6+ Hi-Lo streak or 7+ Mines",
        "weekly_winner": "Earned!" if "weekly_winner" in got else "Finish #1 weekly winner",
        "weekly_loser": "Earned!" if "weekly_loser" in got else "Finish #1 weekly loser",
        "weekly_degen": "Earned!" if "weekly_degen" in got else "Finish #1 weekly degen",
        "ach_10": f"Achievements: {base_count} / 10",
        "invisible_tier": f"Peak Ⓜ{peak:,.0f}/Ⓜ500k or {base_count}/18 achievements",
        "jobs_10": f"Job shifts completed: {total_job_shifts} / 10",
        "quant_r5": f"Quant XP: {q_xp} / 40 (Rank {q_rank}/5)",
        "quant_flawless_20": "Unlocked!" if "quant_flawless_20" in got else "0 / 1 flawless 20/20 MD shift",
        "doctor_r5": f"Doctor XP: {d_xp} / 50 (Rank {d_rank}/5)",
        "swe_r5": f"SWE XP: {s_xp} / 20 (Rank {s_rank}/5)",
        "any_career_r5": f"Highest career rank: Rank {max(q_rank, d_rank, s_rank)} / 5",
        "welfare_10": f"Welfare checks collected: {welfare_cnt} / 10",
        "quant_350": f"Best Quant shift: Ⓜ{best_quant_pay:,.0f} / Ⓜ350",
        "doctor_clean_15": f"Flawless ER shifts: {d_clean} / 15",
        "fired_3": f"Times fired / PIP'd: {total_firings} / 3",
    })
    return got, prog


def unlocked_achievements(db, user_id):
    return unlocked_achievements_with_progress(db, user_id)[0]


def profile_customization_context(db, u):
    got, prog = unlocked_achievements_with_progress(db, u["id"])
    cur_title = u["profile_title"] if "profile_title" in u.keys() else ""
    cur_avatar = u["profile_avatar"] if "profile_avatar" in u.keys() else ""
    cur_nc = u["profile_name_color"] if "profile_name_color" in u.keys() else ""
    titles = [{"key": k, "label": lbl, "color": col, "req": req, "unlocked": ach in got,
               "selected": k == cur_title, "secret": False, "progress": prog.get(ach, "")}
              for k, lbl, col, req, ach in PROFILE_TITLES]
    for k, lbl, col, req, ach in _SECRET_TITLES:
        if ach in got:
            titles.append({"key": k, "label": lbl, "color": col, "req": req, "unlocked": True,
                           "selected": k == cur_title, "secret": True, "progress": "Secret unlocked!"})
    avatars = [{"key": k, "label": lbl, "req": req, "unlocked": (ach is None or ach in got),
                "selected": k == cur_avatar, "secret": False, "progress": prog.get(ach, "") if ach else ""}
               for k, lbl, req, ach in PROFILE_AVATARS]
    for k, lbl, req, ach in _SECRET_AVATARS:
        if ach in got:
            avatars.append({"key": k, "label": lbl, "req": req, "unlocked": True,
                            "selected": k == cur_avatar, "secret": True, "progress": "Secret unlocked!"})
    name_colors = [{"key": k, "label": lbl, "cls": cls, "req": req, "unlocked": (ach is None or ach in got),
                    "selected": k == cur_nc, "secret": False, "progress": prog.get(ach, "") if ach else ""}
                   for k, lbl, cls, req, ach in PROFILE_NAME_COLORS]
    for k, lbl, cls, req, ach in _SECRET_NAME_COLORS:
        if ach in got:
            name_colors.append({"key": k, "label": lbl, "cls": cls, "req": req, "unlocked": True,
                                "selected": k == cur_nc, "secret": True, "progress": "Secret unlocked!"})
    t_lbl, t_col, _ = title_info(cur_title)
    return {"titles": titles, "avatars": avatars, "name_colors": name_colors, "unlocked_count": len(got),
            "cur_title": cur_title, "cur_title_label": t_lbl, "cur_title_color": t_col,
            "cur_avatar": cur_avatar, "cur_name_color": cur_nc}


@app.post("/account/customize")
@login_required
def customize_profile():
    db = get_db()
    u = g.user
    if request.form.get("clear_title"):
        db.execute("UPDATE users SET profile_title = '' WHERE id = ?", (u["id"],))
        flash("Title cleared.", "success")
        return redirect(url_for("account_email") + "#appearance")
    t_key = request.form.get("profile_title", "").strip()
    a_key = request.form.get("profile_avatar", "").strip()
    nc_key = request.form.get("profile_name_color", "").strip()
    if (t_key and t_key not in _TITLE_BY_KEY) or a_key not in _AVATAR_BY_KEY or nc_key not in _NAME_COLOR_BY_KEY:
        flash("Unknown title, profile picture, or name color.", "error")
        return redirect(url_for("account_email") + "#appearance")
    got = unlocked_achievements(db, u["id"])
    t_ach = _TITLE_BY_KEY[t_key][3] if t_key else None
    a_ach = _AVATAR_BY_KEY[a_key][2]
    nc_ach = _NAME_COLOR_BY_KEY[nc_key][3]
    if ((t_ach is not None and t_ach not in got) or
            (a_ach is not None and a_ach not in got) or
            (nc_ach is not None and nc_ach not in got)):
        flash("You haven't unlocked one of those customizations yet.", "error")
        return redirect(url_for("account_email") + "#appearance")
    db.execute("UPDATE users SET profile_title = ?, profile_avatar = ?, profile_name_color = ? WHERE id = ?",
               (t_key, a_key, nc_key, u["id"]))
    flash("Profile appearance updated!", "success")
    return redirect(url_for("account_email") + "#appearance")


def user_worth_history(db, user_id, current_worth, points=100):
    """Build a downsampled net-worth/balance series [{"t": ..., "p": [val]}] for a player's chart."""
    # very old activity rows (from before balances were recorded) have no balance_after: skip them
    rows = db.execute(
        "SELECT created_at, balance_after FROM activity WHERE user_id = ? AND balance_after IS NOT NULL ORDER BY id",
        (user_id,),
    ).fetchall()
    series = [(r["created_at"], round(float(r["balance_after"]), 2)) for r in rows]
    if not series:
        u = db.execute("SELECT created_at, balance FROM users WHERE id = ?", (user_id,)).fetchone()
        if u:
            series.append((u["created_at"], round(float(u["balance"]), 2)))
    if len(series) > points:
        series = [series[round(i * (len(series) - 1) / (points - 1))] for i in range(points)]
    now = now_str()
    cw = round(float(current_worth), 2)
    if not series or series[-1][1] != cw or series[-1][0] != now:
        series.append((now, cw))
    return [{"t": t, "p": [v]} for t, v in series]


def current_job(db, user_id):
    """The player's main job for the header badge: {"title", "emoji", "career"} or None if they've never worked."""
    best = None
    for r in db.execute("SELECT career, xp, total_shifts, total_earned FROM user_careers WHERE user_id = ? "
                        "AND total_shifts > 0", (user_id,)):
        if r["career"] not in jobs.CAREERS:
            continue
        rank, _ = jobs.rank_for_xp(r["career"], int(r["xp"]))
        key = (rank["rank"], r["total_earned"], r["xp"])
        if best is None or key > best[0]:
            best = (key, {"title": rank["title"], "emoji": jobs.CAREERS[r["career"]]["emoji"],
                          "career": jobs.CAREERS[r["career"]]["name"]})
    return best[1] if best else None


def employment_summary(db, user_id, with_today=False):
    """A player's careers for their profile: each career's rank, XP progress and earnings, their main job (highest
    rank, then most earned), totals, recent shifts and, for their own pages, whether today's shift is still open."""
    rows = {r["career"]: r for r in db.execute("SELECT * FROM user_careers WHERE user_id = ?", (user_id,))}
    careers = []
    for key in jobs.CAREER_ORDER:
        meta, row = jobs.CAREERS[key], rows.get(key)
        xp = int(row["xp"]) if row else 0
        cur_r, nxt_r = jobs.rank_for_xp(key, xp)
        pct = 100 if nxt_r is None else min(100, int(100 * (xp - cur_r["min_xp"]) / max(1, nxt_r["min_xp"] - cur_r["min_xp"])))
        careers.append({"key": key, "name": meta["name"], "emoji": meta["emoji"], "xp": xp, "rank": cur_r,
                        "next": nxt_r, "pct": pct, "top_rank": len(meta["ranks"]),
                        "shifts": int(row["total_shifts"]) if row else 0,
                        "clean": int(row["clean_shifts"]) if row else 0,
                        "firings": int(row["firings"]) if row else 0,
                        "earned": float(row["total_earned"]) if row else 0.0})
    worked = [c for c in careers if c["shifts"]]
    main = max(worked, key=lambda c: (c["rank"]["rank"], c["earned"], c["xp"])) if worked else None
    welfare = db.execute("SELECT COUNT(*) AS n, COALESCE(SUM(payout), 0) AS paid FROM job_shifts "
                         "WHERE user_id = ? AND career = 'welfare' AND status = 'done'", (user_id,)).fetchone()
    recent = db.execute("SELECT career, shift_date, payout, xp_delta, outcome, summary FROM job_shifts "
                        "WHERE user_id = ? AND status = 'done' ORDER BY id DESC LIMIT 5", (user_id,)).fetchall()
    out = {"careers": careers, "main": main, "shifts": sum(c["shifts"] for c in careers),
           "earned": sum(c["earned"] for c in careers), "welfare_n": welfare["n"], "welfare_paid": welfare["paid"],
           "recent": [dict(r, name=jobs.CAREERS[r["career"]]["name"] if r["career"] in jobs.CAREERS else "Welfare",
                           emoji=jobs.CAREERS[r["career"]]["emoji"] if r["career"] in jobs.CAREERS else "🧾")
                      for r in recent]}
    if with_today:
        today = date.today().isoformat()
        shift = db.execute("SELECT * FROM job_shifts WHERE user_id = ? AND shift_date = ? LIMIT 1",
                           (user_id, today)).fetchone()
        last_bonus = db.execute("SELECT last_bonus FROM users WHERE id = ?", (user_id,)).fetchone()["last_bonus"]
        out["today"] = ("active" if shift is not None and shift["status"] == "active"
                        else "done" if shift is not None or last_bonus == today else "open")
    return out


@app.route("/u/<username>")
def public_profile(username):
    db = get_db()
    u = db.execute(
        "SELECT u.id, u.username, u.balance, u.created_at, u.is_admin, u.held, u.email_verified, "
        "u.profile_title, u.profile_avatar, u.profile_name_color, c.score AS credit, c.tier AS credit_tier "
        "FROM users u LEFT JOIN user_credit c ON c.user_id = u.id WHERE u.username = ? COLLATE NOCASE",
        (username,),
    ).fetchone()
    if u is None or (u["held"] and not (g.user and (g.user["is_admin"] or g.user["id"] == u["id"]))):
        abort(404)
    uid = u["id"]
    worths = net_worths(db)
    my_worth = worths.get(uid, u["balance"])
    books = open_book_values(db).get(uid, {})
    invested = sum(books.values())

    # Leaderboard rank among listed players
    all_listed = db.execute("SELECT id FROM users WHERE held = 0 AND email_verified = 1").fetchall()
    ranked = sorted((worths.get(r["id"], 0.0), r["id"]) for r in all_listed)
    ranked.reverse()
    rank = next((i + 1 for i, (_, rid) in enumerate(ranked) if rid == uid), None)

    history = user_worth_history(db, uid, my_worth)
    got = unlocked_achievements(db, uid)
    t_lbl, t_col, t_req = title_info(u["profile_title"])
    nc_cls = name_color_class(u["profile_name_color"])

    trade_stats = db.execute(
        "SELECT COUNT(*) AS n_trades, COUNT(DISTINCT market_id) AS n_mkts, COALESCE(SUM(ABS(amount)), 0) AS vol "
        "FROM trades WHERE user_id = ?", (uid,)
    ).fetchone()
    won_mkts = db.execute(
        "SELECT COUNT(DISTINCT market_id) FROM activity WHERE user_id = ? AND kind = 'payout' AND market_id IS NOT NULL",
        (uid,),
    ).fetchone()[0]
    casino_stats = db.execute(
        "SELECT COUNT(*) AS n, COALESCE(SUM(bet), 0) AS wagered, COALESCE(SUM(payout), 0) AS paid, "
        "COALESCE(MAX(payout), 0) AS best_win FROM casino_games WHERE user_id = ? AND status = 'done'", (uid,)
    ).fetchone()
    lotto_stats = db.execute(
        "SELECT COUNT(*) AS n, COALESCE(SUM(payout), 0) AS paid FROM lottery_tickets WHERE user_id = ?", (uid,)
    ).fetchone()

    # Public open positions (LMSR + Moving-Line)
    open_pos = []
    for p in db.execute(
        "SELECT p.shares, p.cost, p.side, o.label, o.market_id, m.question FROM positions p "
        "JOIN outcomes o ON o.id = p.outcome_id JOIN markets m ON m.id = o.market_id "
        "WHERE p.user_id = ? AND m.status = 'open' AND p.shares >= 0.005 ORDER BY p.cost DESC LIMIT 12", (uid,)
    ).fetchall():
        open_pos.append({
            "market_id": p["market_id"], "question": p["question"],
            "pick": side_label(p["label"], p["side"] or "for"),
            "detail": f"{p['shares']:,.1f} sh", "cost": p["cost"],
        })
    for lb in db.execute(
        "SELECT lb.side, lb.stake, lb.locked_line, lb.market_id, m.question, m.ou_unit FROM line_bets lb "
        "JOIN markets m ON m.id = lb.market_id "
        "WHERE lb.user_id = ? AND lb.status = 'open' AND m.status = 'open' ORDER BY lb.stake DESC LIMIT 12", (uid,)
    ).fetchall():
        open_pos.append({
            "market_id": lb["market_id"], "question": lb["question"],
            "pick": f"{'Over' if lb['side'] == 'over' else 'Under'} {line_text(lb['locked_line'], lb['ou_unit'])}",
            "detail": "50/50", "cost": lb["stake"],
        })

    return render_template(
        "user_profile.html", target=u, worth=my_worth, invested=invested, rank=rank,
        total_players=len(ranked), history=history, unlocked_count=len(got),
        title_label=t_lbl, title_color=t_col, title_req=t_req,
        avatar_key=u["profile_avatar"] or "", name_color=nc_cls,
        trade_stats=trade_stats, won_mkts=won_mkts, casino_stats=casino_stats,
        lotto_stats=lotto_stats, open_pos=open_pos,
        is_me=bool(g.user and g.user["id"] == uid),
        emp=employment_summary(db, uid, with_today=bool(g.user and g.user["id"] == uid)),
    )


@app.route("/profile", methods=["GET", "POST"])
@app.route("/account/email", methods=["GET", "POST"])
@login_required
def account_email():
    """Profile settings (and email confirmation gate for accounts without a confirmed email)."""
    db = get_db()
    u = g.user
    challenge = db.execute("SELECT * FROM login_challenges WHERE username = ?", (u["username"],)).fetchone()
    if request.method == "POST":
        action = request.form.get("action", "")
        if action in ("send", "resend"):
            email = request.form.get("email", "").strip() if action == "send" else (challenge["email"] if challenge else "")
            if not EMAIL_RE.match(email or "") or security.normalize_email(email)[1] is None:
                flash("Enter a valid email address.", "error")
            elif problem := email_problem(db, email, except_id=u["id"], username=u["username"]):
                log_event("email_refused", detail=f"{security.normalize_email(email)[1]}: {problem[:80]}")
                flash(problem, "error")
            elif wait := code_wait(u["id"], email):
                log_event("email_code_wait", detail=f"asked again with {wait}s to go")
                flash(f"We just sent a code. Wait {wait} seconds before asking for another.", "error")
            elif rate_limited(("email-code", u["id"]), 5, 3600) or rate_limited(("email-code-ip", request.remote_addr), 30, 3600):
                log_event("email_code_rate_limited", detail="5 an hour per account or 30 an hour per IP")
                flash("Too many codes requested. Try again later.", "error")
            else:
                send_email_code(db, u["id"], u["username"], security.normalize_email(email)[0])
            return redirect(url_for("account_email"))
        if action == "change":
            db.execute("DELETE FROM login_challenges WHERE username = ?", (u["username"],))
            return redirect(url_for("account_email"))
        if action == "verify":
            code = request.form.get("code", "").strip()
            if not challenge or not challenge["email"] or challenge["expires_at"] < time.time() \
                    or challenge["attempts"] >= LOGIN_CODE_MAX_ATTEMPTS:
                log_event("email_code_expired", detail="no code pending, expired, or too many wrong tries")
                db.execute("DELETE FROM login_challenges WHERE username = ?", (u["username"],))
                flash("That code expired. Enter your email to get a new one.", "error")
            elif not hmac.compare_digest(challenge["code_hash"], login_code_hash(u["username"], code)):
                db.execute("UPDATE login_challenges SET attempts = attempts + 1 WHERE username = ?", (u["username"],))
                log_event("email_code_wrong", detail=f"wrong try {challenge['attempts'] + 1} of {LOGIN_CODE_MAX_ATTEMPTS}")
                flash("That code isn't right. Check the email and try again.", "error")
            else:
                # Re-check and claim the address in one transaction, so two people can't both confirm one mailbox.
                db.execute("BEGIN IMMEDIATE")
                try:
                    problem = email_problem(db, challenge["email"], except_id=u["id"], username=u["username"])
                    if problem:
                        db.execute("DELETE FROM login_challenges WHERE username = ?", (u["username"],))
                        db.execute("COMMIT")
                        log_event("email_refused", detail=f"at confirmation: {problem[:80]}")
                        flash(problem, "error")
                        return redirect(url_for("account_email"))
                    canon = security.normalize_email(challenge["email"])[1]
                    db.execute("UPDATE users SET email = ?, email_canonical = ?, email_verified = 1 WHERE id = ?",
                               (challenge["email"], canon, u["id"]))
                    claim_email(db, canon, u["username"])
                    db.execute("DELETE FROM login_challenges WHERE username = ?", (u["username"],))
                    db.execute("COMMIT")
                except Exception:
                    db.execute("ROLLBACK")
                    raise
                try:
                    write_email_csv(db)
                except OSError:
                    current_app.logger.exception("Couldn't update people.csv.")
                log_event("email_verified", detail=f"{security.normalize_email(challenge['email'])[1]}")
                track(db, u["id"], u["username"], "verify")
                flash("Email confirmed. You're all set!", "success")
                return redirect(url_for("index"))
            return redirect(url_for("account_email"))
    pending = challenge["email"] if challenge and challenge["email"] and challenge["expires_at"] >= time.time() else None
    custom = profile_customization_context(db, u) if u["email_verified"] else None
    return render_template("account_email.html", pending=pending,
                           current=u["email"] if u["email_verified"] else None, custom=custom,
                           emp=employment_summary(db, u["id"], with_today=True) if custom else None)


@app.post("/account/username")
@login_required
def change_username():
    new_name = request.form.get("username", "").strip()
    old_name = g.user["username"]
    if rate_limited(("change-username", g.user["id"]), 10, 3600):
        flash("You're changing your name too often. Try again later.", "error")
    elif not USERNAME_RE.match(new_name):
        flash("Name must be 3–20 characters: letters, numbers, _, - or .", "error")
    elif new_name == old_name:
        flash("That's already your name.", "info")
    elif OWNER_USERNAME and (
        (old_name.lower() == OWNER_USERNAME.lower() and new_name.lower() != OWNER_USERNAME.lower())
        or (old_name.lower() != OWNER_USERNAME.lower() and new_name.lower() == OWNER_USERNAME.lower())
    ):
        flash("That username is reserved for the site owner.", "error")
    else:
        db = get_db()
        taken = db.execute(
            "SELECT id FROM users WHERE username = ? COLLATE NOCASE AND id != ?",
            (new_name, g.user["id"]),
        ).fetchone()
        if taken:
            flash("That name is already taken.", "error")
        else:
            db.execute("BEGIN IMMEDIATE")
            try:
                db.execute("UPDATE users SET username = ? WHERE id = ?", (new_name, g.user["id"]))
                db.execute("UPDATE sightings SET username = ? WHERE user_id = ?", (new_name, g.user["id"]))
                db.execute("DELETE FROM login_challenges WHERE username = ? COLLATE NOCASE", (old_name,))
                db.execute("COMMIT")
            except sqlite3.IntegrityError:
                db.execute("ROLLBACK")
                flash("That name is already taken.", "error")
                return redirect(url_for("account_email"))
            except Exception:
                db.execute("ROLLBACK")
                raise
            try:
                write_email_csv(db)
            except OSError:
                current_app.logger.exception("Couldn't update people.csv.")
            log_event("username_changed", detail=f"{old_name} -> {new_name}")
            flash(f"Your name is now {new_name}.", "success")
    return redirect(url_for("account_email"))


def set_temporary_password(db, user_id):
    """Give a user a new random password, sign them out everywhere and clear their login lockout.
    Returns the password (shown once to whoever reset it)."""
    pw = secrets.token_urlsafe(9)  # 12 URL-safe characters
    name = db.execute("SELECT username FROM users WHERE id = ?", (user_id,)).fetchone()["username"]
    db.execute("UPDATE users SET password_hash = ?, session_gen = session_gen + 1 WHERE id = ?",
               (generate_password_hash(pw), user_id))
    clear_login_failures(name)
    return pw


@app.post("/account/password")
@login_required
def change_password():
    cur, new = request.form.get("current", ""), request.form.get("new", "")
    if rate_limited(("change-password", request.remote_addr), 30, 60):
        log_event("password_change_failed", detail="rate limited")
        flash("Too many attempts. Wait a minute and try again.", "error")
    elif not cur:
        flash("Enter your current password.", "error")
    elif not check_password_hash(g.user["password_hash"], cur):
        log_event("password_change_failed", detail="current password was wrong")
        flash("Your current password is wrong.", "error")
    elif not PASSWORD_MIN <= len(new) <= PASSWORD_MAX:
        flash(f"Password must be {PASSWORD_MIN}–{PASSWORD_MAX} characters.", "error")
    elif new != request.form.get("confirm", ""):
        flash("Passwords don't match.", "error")
    else:
        db = get_db()
        db.execute("UPDATE users SET password_hash = ?, session_gen = session_gen + 1 WHERE id = ?",
                   (generate_password_hash(new), g.user["id"]))
        session["gen"] = g.user["session_gen"] + 1  # keep this device signed in; every other one is signed out
        log_event("password_changed", detail="other devices were signed out")
        flash("Password changed.", "success")
    # safe_path also refuses "/\\host" and other tricks that would send people to another site
    return redirect(safe_path((request.form.get("next") or "").strip(), url_for("portfolio") + "#account"))


@app.post("/logout")
def logout():
    if g.get("user") is not None:
        log_event("logout", user=g.user)
    session.clear()
    return redirect(url_for("index"))


def claim_welfare(db, user_id):
    """Collect today's Ⓜ50 welfare check, consuming today's single job/welfare daily slot. Returns True if paid."""
    today = date.today().isoformat()
    now_s = now_str()
    db.execute("BEGIN IMMEDIATE")
    try:
        already = db.execute(
            "SELECT 1 FROM job_shifts WHERE user_id = ? AND shift_date = ? LIMIT 1", (user_id, today)
        ).fetchone()
        u = db.execute("SELECT last_bonus FROM users WHERE id = ?", (user_id,)).fetchone()
        if already or (u and u["last_bonus"] == today):
            db.execute("ROLLBACK")
            return False
        db.execute("UPDATE users SET balance = ROUND(balance + ?, 2), last_bonus = ? WHERE id = ?",
                   (jobs.WELFARE_AMOUNT, today, user_id))
        db.execute(
            "INSERT INTO job_shifts (user_id, career, shift_date, status, started_at, ends_at, state, "
            "payout, xp_delta, outcome, summary, finished_at) VALUES (?, 'welfare', ?, 'done', ?, ?, '{}', ?, 0, 'welfare', ?, ?)",
            (user_id, today, now_s, now_s, jobs.WELFARE_AMOUNT,
             f"Collected Ⓜ{jobs.WELFARE_AMOUNT:.0f} welfare check (unemployed behavior)", now_s),
        )
        log_activity(db, user_id, "bonus", jobs.WELFARE_AMOUNT, None,
                     f"Collected Ⓜ{jobs.WELFARE_AMOUNT:,.2f} welfare check (unemployed behavior)")
        db.execute("COMMIT")
        return True
    except Exception:
        db.execute("ROLLBACK")
        raise


def _finish_job_shift_tx(db, shift_row, elapsed_sec=None):
    """Finalize an active job shift inside an open DB transaction. Returns result dict."""
    uid = shift_row["user_id"]
    career = shift_row["career"]
    state = json.loads(shift_row["state"] or "{}")
    now_dt = datetime.now()
    now_s = now_dt.strftime("%Y-%m-%d %H:%M:%S")
    if elapsed_sec is None:
        elapsed_sec = max(0.0, (now_dt - parse_dt(shift_row["started_at"])).total_seconds())

    car = db.execute("SELECT * FROM user_careers WHERE user_id = ? AND career = ?", (uid, career)).fetchone()
    old_xp = int(car["xp"]) if car else 0
    prev_clean = int(car["clean_shifts"]) if car else 0
    old_rank_info, _ = jobs.rank_for_xp(career, old_xp)

    if career == "quant":
        payout, xp_delta, outcome, summary, is_clean = jobs.settle_quant_shift(state, old_rank_info)
    elif career == "doctor":
        payout, xp_delta, outcome, summary, is_clean = jobs.settle_doctor_shift(state, old_rank_info, elapsed_sec, prev_clean)
    else:
        payout, xp_delta, outcome, summary, is_clean = jobs.settle_swe_shift(state, old_rank_info)

    new_xp, old_r, new_r, grad_bonus = jobs.apply_xp_delta(career, old_xp, xp_delta)
    total_pay = cents(payout + grad_bonus)
    promo_note = ""
    if new_r["rank"] > old_r["rank"]:
        promo_note = f" Promoted to {new_r['title']}!" + (f" (+Ⓜ{grad_bonus:,.0f} graduation bonus)" if grad_bonus > 0 else "")
    elif new_r["rank"] < old_r["rank"]:
        promo_note = f" Demoted to {new_r['title']}."
    full_summary = summary + promo_note

    if car is None:
        db.execute(
            "INSERT INTO user_careers (user_id, career, xp, total_shifts, clean_shifts, firings, total_earned, updated_at) "
            "VALUES (?, ?, ?, 1, ?, ?, ?, ?)",
            (uid, career, new_xp, 1 if is_clean else 0, 1 if outcome == "fired" else 0, total_pay, now_s),
        )
    else:
        db.execute(
            "UPDATE user_careers SET xp = ?, total_shifts = total_shifts + 1, clean_shifts = clean_shifts + ?, "
            "firings = firings + ?, total_earned = ROUND(total_earned + ?, 2), updated_at = ? "
            "WHERE user_id = ? AND career = ?",
            (new_xp, 1 if is_clean else 0, 1 if outcome == "fired" else 0, total_pay, now_s, uid, career),
        )
    db.execute(
        "UPDATE job_shifts SET status = 'done', state = ?, payout = ?, xp_delta = ?, outcome = ?, summary = ?, finished_at = ? "
        "WHERE id = ?",
        (json.dumps(state), total_pay, xp_delta, outcome, full_summary, now_s, shift_row["id"]),
    )
    if total_pay > 0:
        db.execute("UPDATE users SET balance = ROUND(balance + ?, 2) WHERE id = ?", (total_pay, uid))
    log_activity(db, uid, "job", total_pay, None, f"{jobs.CAREERS[career]['name']} ({old_r['title']}): {full_summary}")
    return {
        "career": career, "payout": total_pay, "base_pay": payout, "grad_bonus": grad_bonus,
        "xp_delta": xp_delta, "new_xp": new_xp, "old_rank": old_r, "new_rank": new_r,
        "outcome": outcome, "summary": full_summary,
    }


def settle_due_jobs(db):
    """Auto-settle any active job shifts whose shift timer has expired (e.g. a 1-hour SWE shift)."""
    now_s = now_str()
    due = db.execute("SELECT * FROM job_shifts WHERE status = 'active' AND ends_at <= ?", (now_s,)).fetchall()
    if not due:
        return 0
    db.execute("BEGIN IMMEDIATE")
    count = 0
    try:
        for row in db.execute("SELECT * FROM job_shifts WHERE status = 'active' AND ends_at <= ?", (now_s,)).fetchall():
            dur = jobs.CAREERS[row["career"]]["duration_sec"]
            _finish_job_shift_tx(db, row, elapsed_sec=float(dur))
            count += 1
        db.execute("COMMIT")
    except Exception:
        db.execute("ROLLBACK")
        raise
    return count


def start_job_shift(db, user_id, career):
    """Start today's job shift in `career` ('quant' | 'doctor' | 'swe'). Consumes today's daily slot."""
    if career not in jobs.CAREERS:
        raise TradeError("Pick a valid career.")
    settle_due_jobs(db)
    today = date.today().isoformat()
    now_dt = datetime.now()
    now_s = now_dt.strftime("%Y-%m-%d %H:%M:%S")
    ends_s = (now_dt + timedelta(seconds=jobs.CAREERS[career]["duration_sec"])).strftime("%Y-%m-%d %H:%M:%S")
    db.execute("BEGIN IMMEDIATE")
    try:
        already = db.execute(
            "SELECT career, status FROM job_shifts WHERE user_id = ? AND shift_date = ? LIMIT 1", (user_id, today)
        ).fetchone()
        u = db.execute("SELECT last_bonus FROM users WHERE id = ?", (user_id,)).fetchone()
        if already:
            if already["career"] == "welfare":
                raise TradeError("You already collected Welfare today. You can't work a shift on the same day!")
            raise TradeError("You already worked (or started) today's shift. Come back tomorrow!")
        if u and u["last_bonus"] == today:
            raise TradeError("You already used today's daily slot. Come back tomorrow!")
        car = db.execute("SELECT xp FROM user_careers WHERE user_id = ? AND career = ?", (user_id, career)).fetchone()
        xp = int(car["xp"]) if car else 0
        rank_info, _ = jobs.rank_for_xp(career, xp)
        if career == "quant":
            st = jobs.new_quant_state(rank_info["rank"], now_ts=time.time())
        elif career == "doctor":
            st = jobs.new_doctor_state(rank_info["rank"])
        else:
            st = jobs.new_swe_state(rank_info["rank"])
        db.execute("UPDATE users SET last_bonus = ? WHERE id = ?", (today, user_id))
        cur = db.execute(
            "INSERT INTO job_shifts (user_id, career, shift_date, status, started_at, ends_at, state) "
            "VALUES (?, ?, ?, 'active', ?, ?, ?)",
            (user_id, career, today, now_s, ends_s, json.dumps(st)),
        )
        db.execute("COMMIT")
        return cur.lastrowid
    except Exception:
        db.execute("ROLLBACK")
        raise


def finish_job_shift(db, user_id):
    """Finish the user's currently active job shift and pay out."""
    db.execute("BEGIN IMMEDIATE")
    try:
        row = db.execute(
            "SELECT * FROM job_shifts WHERE user_id = ? AND status = 'active' ORDER BY id DESC LIMIT 1", (user_id,)
        ).fetchone()
        if row is None:
            raise TradeError("You don't have an active shift to finish.")
        res = _finish_job_shift_tx(db, row)
        db.execute("COMMIT")
        return res
    except Exception:
        db.execute("ROLLBACK")
        raise


@app.route("/jobs")
@login_required
def jobs_page():
    db = get_db()
    settle_due_jobs(db)
    uid = g.user["id"]
    today = date.today().isoformat()
    today_shift = db.execute(
        "SELECT * FROM job_shifts WHERE user_id = ? AND shift_date = ? LIMIT 1", (uid, today)
    ).fetchone()
    active_shift = db.execute(
        "SELECT * FROM job_shifts WHERE user_id = ? AND status = 'active' ORDER BY id DESC LIMIT 1", (uid,)
    ).fetchone()
    can_work_today = (today_shift is None) and (g.user["last_bonus"] != today)

    car_rows = {r["career"]: r for r in db.execute("SELECT * FROM user_careers WHERE user_id = ?", (uid,))}
    career_cards = []
    for key in jobs.CAREER_ORDER:
        meta = jobs.CAREERS[key]
        row = car_rows.get(key)
        xp = int(row["xp"]) if row else 0
        cur_r, nxt_r = jobs.rank_for_xp(key, xp)
        pct = 100 if nxt_r is None else min(100, int(100 * (xp - cur_r["min_xp"]) / max(1, nxt_r["min_xp"] - cur_r["min_xp"])))
        career_cards.append({
            **meta,
            "xp": xp,
            "total_shifts": int(row["total_shifts"]) if row else 0,
            "clean_shifts": int(row["clean_shifts"]) if row else 0,
            "firings": int(row["firings"]) if row else 0,
            "total_earned": float(row["total_earned"]) if row else 0.0,
            "cur_rank": cur_r,
            "next_rank": nxt_r,
            "pct": pct,
        })

    active_payload = None
    if active_shift is not None:
        now_dt = datetime.now()
        elapsed = max(0.0, (now_dt - parse_dt(active_shift["started_at"])).total_seconds())
        dur = jobs.CAREERS[active_shift["career"]]["duration_sec"]
        rem = max(0.0, dur - elapsed)
        st = json.loads(active_shift["state"] or "{}")
        # Strip answer and internal prompt history from quant payload sent to browser
        safe_st = dict(st)
        if active_shift["career"] == "quant":
            safe_st.pop("seen_prompts", None)
            if "current" in safe_st:
                safe_st["current"] = {k: v for k, v in safe_st["current"].items() if k != "answer"}
        car_xp = int(car_rows[active_shift["career"]]["xp"]) if active_shift["career"] in car_rows else 0
        cur_r, _ = jobs.rank_for_xp(active_shift["career"], car_xp)
        active_payload = {
            "id": active_shift["id"], "career": active_shift["career"],
            "meta": jobs.CAREERS[active_shift["career"]], "rank": cur_r,
            "elapsed": round(elapsed, 2), "remaining": round(rem, 2), "duration": dur,
            "state": safe_st,
        }

    recent_shifts = db.execute(
        "SELECT * FROM job_shifts WHERE user_id = ? AND status = 'done' ORDER BY id DESC LIMIT 12", (uid,)
    ).fetchall()

    # Public Company Directory: every player's highest-paying / active career, rank, salary, shifts & earnings
    all_careers = db.execute(
        "SELECT uc.*, u.username, u.profile_avatar, u.profile_title, u.profile_name_color "
        "FROM user_careers uc JOIN users u ON u.id = uc.user_id WHERE u.held = 0"
    ).fetchall()
    by_user = {}
    for r in all_careers:
        cur_r, _ = jobs.rank_for_xp(r["career"], int(r["xp"]))
        entry = by_user.get(r["user_id"])
        rec = {
            "username": r["username"],
            "avatar_key": r["profile_avatar"] or "",
            "name_color": name_color_class(r["profile_name_color"]),
            "title": title_info(r["profile_title"])[0],
            "title_color": title_info(r["profile_title"])[1],
            "career_key": r["career"],
            "career_name": jobs.CAREERS[r["career"]]["name"],
            "career_emoji": jobs.CAREERS[r["career"]]["emoji"],
            "rank_num": cur_r["rank"],
            "rank_title": cur_r["title"],
            "xp": int(r["xp"]),
            "salary": float(cur_r["pay"]),
            "total_shifts": int(r["total_shifts"]),
            "total_earned": float(r["total_earned"]),
            "is_me": r["user_id"] == uid,
        }
        if entry is None:
            by_user[r["user_id"]] = rec
        else:
            entry["total_shifts"] += rec["total_shifts"]
            entry["total_earned"] = round(entry["total_earned"] + rec["total_earned"], 2)
            # Highlight the career with the highest rank/salary
            if (rec["salary"], rec["rank_num"], rec["xp"]) > (entry["salary"], entry["rank_num"], entry["xp"]):
                rec["total_shifts"] = entry["total_shifts"]
                rec["total_earned"] = entry["total_earned"]
                by_user[r["user_id"]] = rec
    directory = sorted(by_user.values(), key=lambda x: (-x["salary"], -x["rank_num"], -x["total_earned"]))

    quant_pledged = bool(g.user["quant_pledged"]) if "quant_pledged" in g.user.keys() else False
    return render_template(
        "jobs.html", careers=career_cards, active_shift=active_payload, today_shift=today_shift,
        can_work_today=can_work_today, recent_shifts=recent_shifts, directory=directory,
        quant_pledged=quant_pledged,
        WELFARE_AMOUNT=jobs.WELFARE_AMOUNT, DOCTOR_TREATMENTS=jobs.DOCTOR_TREATMENTS,
        SWE_PING_MINUTES=jobs.SWE_PING_MINUTES,
    )


@app.post("/jobs/welfare")
@login_required
def jobs_welfare():
    before = g.user["balance"]
    if claim_welfare(get_db(), g.user["id"]):
        flash(f"Collected your Ⓜ{jobs.WELFARE_AMOUNT:.0f} welfare check. (No shift allowed today!)", "success")
        session["celebrate"] = {"kind": "bonus", "from": before}
    else:
        flash("You already used today's job / welfare slot. Come back tomorrow.", "error")
    return redirect(url_for("jobs_page"))


@app.post("/jobs/start")
@login_required
def jobs_start():
    db = get_db()
    career = (request.form.get("career") or "").strip().lower()
    need_pledge_save = False
    if career == "quant":
        pledged = bool(g.user["quant_pledged"]) if "quant_pledged" in g.user.keys() else False
        if not pledged:
            if request.form.get("pledge") != "1":
                flash("Please check the no-calculator honor pledge before your first Quant shift.", "error")
                return redirect(url_for("jobs_page"))
            need_pledge_save = True
    try:
        start_job_shift(db, g.user["id"], career)
        if need_pledge_save:
            db.execute("UPDATE users SET quant_pledged = 1 WHERE id = ?", (g.user["id"],))
            db.commit()
        flash(f"Clocked in for {jobs.CAREERS[career]['name']}!", "success")
    except TradeError as e:
        flash(str(e), "error")
    return redirect(url_for("jobs_page"))


@app.post("/jobs/tab-blur")
@login_required
def jobs_tab_blur():
    """Silently record when a player switches away from the tab during an active Quant/Doctor shift (admin audit)."""
    db = get_db()
    row = db.execute(
        "SELECT id FROM job_shifts WHERE user_id = ? AND status = 'active' AND career IN ('quant', 'doctor') "
        "ORDER BY id DESC LIMIT 1", (g.user["id"],)
    ).fetchone()
    if row:
        db.execute("UPDATE job_shifts SET tab_leaves = tab_leaves + 1 WHERE id = ?", (row["id"],))
        db.commit()
    return jsonify(ok=True)


@app.post("/jobs/action")
@login_required
def jobs_action():
    db = get_db()
    uid = g.user["id"]
    db.execute("BEGIN IMMEDIATE")
    try:
        row = db.execute(
            "SELECT * FROM job_shifts WHERE user_id = ? AND status = 'active' ORDER BY id DESC LIMIT 1", (uid,)
        ).fetchone()
        if row is None:
            db.execute("ROLLBACK")
            return jsonify(ok=False, error="No active shift."), 400
        now_dt = datetime.now()
        elapsed = max(0.0, (now_dt - parse_dt(row["started_at"])).total_seconds())
        dur = jobs.CAREERS[row["career"]]["duration_sec"]
        if elapsed > dur + 3.0:
            res = _finish_job_shift_tx(db, row, elapsed_sec=float(dur))
            db.execute("COMMIT")
            bal = db.execute("SELECT balance FROM users WHERE id = ?", (uid,)).fetchone()["balance"]
            return jsonify(ok=True, finished=True, result=res, balance=bal)

        state = json.loads(row["state"] or "{}")
        career = row["career"]
        extra = {}
        if career == "quant":
            ans = request.form.get("answer", "")
            skip = request.form.get("skip") == "1"
            g_res = jobs.grade_quant_answer(state, ans, now_ts=time.time(), skip=skip)
            extra = {
                "outcome": g_res["outcome"], "correct": g_res["correct"], "expected": g_res["expected"],
                "fast": g_res["is_fast"], "attempt": g_res["attempt"],
                "fast_solves": state.get("fast_solves", 0),
                "score": g_res["eff_score"], "wrong": state["wrong"], "streak": state["streak"],
                "next_prompt": {k: v for k, v in state["current"].items() if k != "answer"},
            }
        elif career == "doctor":
            pid = request.form.get("patient_id", type=int) or 0
            treat = (request.form.get("treatment") or "").strip().lower()
            ok, msg = jobs.treat_doctor_patient(state, pid, treat, elapsed)
            extra = {
                "treated": ok, "message": msg, "saved": state["saved"],
                "code_blues": state["code_blues"], "patients": state["patients"],
            }
        elif career == "swe":
            pidx = request.form.get("ping_index", type=int)
            typed = request.form.get("text", "")
            if pidx is None:
                db.execute("ROLLBACK")
                return jsonify(ok=False, error="Missing ping index."), 400
            ok, msg = jobs.submit_swe_ping(state, pidx, typed, elapsed)
            extra = {"answered": ok, "message": msg, "completed": state["completed"], "pings": state["pings"]}
        else:
            db.execute("ROLLBACK")
            return jsonify(ok=False, error="Invalid career."), 400

        db.execute("UPDATE job_shifts SET state = ? WHERE id = ?", (json.dumps(state), row["id"]))
        # Auto-finish shifts early as soon as their completion/termination metric is reached!
        auto_done = False
        res = None
        if career == "quant":
            rank_info = jobs.CAREERS["quant"]["ranks"][max(0, min(4, int(state.get("rank", 1)) - 1))]
            if jobs.quant_max_reached(state, rank_info):
                res = _finish_job_shift_tx(db, db.execute("SELECT * FROM job_shifts WHERE id = ?", (row["id"],)).fetchone(), elapsed)
                auto_done = True
        elif career == "doctor" and jobs.doctor_shift_done(state):
            res = _finish_job_shift_tx(db, db.execute("SELECT * FROM job_shifts WHERE id = ?", (row["id"],)).fetchone(), elapsed)
            auto_done = True
        elif career == "swe" and state["completed"] >= len(state["pings"]):
            res = _finish_job_shift_tx(db, db.execute("SELECT * FROM job_shifts WHERE id = ?", (row["id"],)).fetchone(), elapsed)
            auto_done = True
        db.execute("COMMIT")
        if auto_done and res:
            flash(res["summary"], "error" if res["outcome"] == "fired" else "success")
        bal = db.execute("SELECT balance FROM users WHERE id = ?", (uid,)).fetchone()["balance"]
        return jsonify(ok=True, finished=auto_done, result=res, remaining=max(0.0, round(dur - elapsed, 1)), balance=bal, **extra)
    except Exception:
        db.execute("ROLLBACK")
        raise


@app.post("/jobs/finish")
@login_required
def jobs_finish():
    wants_json = request.headers.get("X-Requested-With") == "fetch"
    try:
        before = g.user["balance"]
        res = finish_job_shift(get_db(), g.user["id"])
        bal = get_db().execute("SELECT balance FROM users WHERE id = ?", (g.user["id"],)).fetchone()["balance"]
        if wants_json:
            return jsonify(ok=True, finished=True, result=res, balance_from=before, balance=bal)
        flash(res["summary"], "error" if res["outcome"] == "fired" else "success")
    except TradeError as e:
        if wants_json:
            return jsonify(ok=False, error=str(e))
        flash(str(e), "error")
    return redirect(url_for("jobs_page"))


@app.post("/bonus")
@login_required
def bonus():
    """Backwards-compatible alias for Collect Welfare (Ⓜ50, consumes today's single job/welfare slot)."""
    before = g.user["balance"]
    if claim_welfare(get_db(), g.user["id"]):
        flash(f"Claimed your daily {jobs.WELFARE_AMOUNT:.0f} {CURRENCY} welfare check!", "success")
        session["celebrate"] = {"kind": "bonus", "from": before}
    else:
        flash("You already claimed today's bonus or worked a shift. Come back tomorrow.", "error")
    return redirect(referrer_or(url_for("index")))


# ---------------------------------------------------------------- routes: markets

STATE_ORDER = ["open", "closed", "proposed", "disputed", "resolved", "cancelled"]
STATUS_TABS = [("open", "Open"), ("closed", "Awaiting result"), ("resolved", "Resolved"),
               ("cancelled", "Cancelled"), ("all", "All")]


def matches_status(state, status):
    if status == "closed":  # "Awaiting result" also covers results that are proposed or disputed
        return state in ("closed", "proposed", "disputed")
    return status == "all" or state == status


@app.route("/")
def index():
    """Every market is rendered (in one fixed order) and the status/topic filters just hide cards: the server
    marks the ones that don't match the query string hidden, and static/app.js flips them on click with no
    request. Order: grouped by state; open by featured then volume; awaiting by closing time; settled newest first."""
    db = get_db()
    status = request.args.get("status", "open")
    status = status if status in dict(STATUS_TABS) else "open"
    cat = request.args.get("cat", "")
    cat = cat if cat in CATEGORIES else ""
    markets = bundle_many(db, db.execute("SELECT * FROM markets ORDER BY closes_at").fetchall())

    starred_ids = set()
    if g.user:
        starred_ids = {r["market_id"] for r in db.execute(
            "SELECT market_id FROM market_stars WHERE user_id = ?", (g.user["id"],))}

    def sort_key(b):
        rank = STATE_ORDER.index(b["state"])
        star = 0 if b["m"]["id"] in starred_ids else 1
        if b["state"] == "open":
            return (rank, star, -b["m"]["featured"], b["m"]["closes_at"], -b["volume"])
        if b["state"] in ("resolved", "cancelled"):  # newest first; ISO strings sort as dates
            return (rank, star, 0, "".join(chr(0x10FFFF - ord(ch)) for ch in (b["m"]["resolved_at"] or "")), 0)
        return (rank, star, 0, b["m"]["closes_at"], 0)
    markets.sort(key=sort_key)
    visible = {b["m"]["id"] for b in markets
               if matches_status(b["state"], status) and (not cat or b["m"]["category"] == cat)}
    live = [b for b in markets if b["state"] == "open"]
    trends = price_trends(db, [b["m"]["id"] for b in markets if b["state"] in ("open", "closed", "proposed",
                                                                               "disputed")])
    for b in markets:
        b["trend"] = trends.get(b["m"]["id"])
    # Movers: the open markets whose price moved most in the last day (a binary market by its first outcome,
    # a multiple-choice one by whichever outcome moved most).
    movers = []
    for b in live:
        if not b["trend"]:
            continue
        idx = 0 if b["binary"] else max(range(len(b["outcomes"])), key=lambda i: abs(b["trend"]["delta"][i])
                                        if i < len(b["trend"]["delta"]) else 0)
        delta = b["trend"]["delta"][idx] if idx < len(b["trend"]["delta"]) else 0
        if b.get("moving_line") and b["m"]["line_step"]:
            # a moving line's trend tracks the line, not a price: rank it by how much that move changes the odds of
            # a bet placed a day ago, so it sits fairly next to price moves
            delta = line_win_chance("over", 0.0, delta, line_spread(b["m"])) - 0.5
        if abs(delta) >= 0.005:
            movers.append({"b": b, "o": b["outcomes"][idx], "idx": idx, "delta": delta})
    movers.sort(key=lambda x: -abs(x["delta"]))
    spotlight = [b for b in live if b["m"]["featured"]][:5]
    return render_template("index.html", markets=markets, visible=visible, status=status, cat=cat,
                           tabs=STATUS_TABS, movers=movers[:8], spotlight=spotlight,
                           starred_ids=starred_ids, default_view=(status == "open" and not cat),
                           bracket=featured_bracket(db, g.user))


@app.post("/market/<int:mid>/star")
@login_required
def toggle_star_market(mid):
    db = get_db()
    if db.execute("SELECT 1 FROM markets WHERE id = ?", (mid,)).fetchone() is None:
        abort(404)
    exists = db.execute("SELECT 1 FROM market_stars WHERE user_id = ? AND market_id = ?",
                        (g.user["id"], mid)).fetchone()
    if exists:
        db.execute("DELETE FROM market_stars WHERE user_id = ? AND market_id = ?", (g.user["id"], mid))
        starred = False
    else:
        db.execute("INSERT OR IGNORE INTO market_stars (user_id, market_id, created_at) VALUES (?, ?, ?)",
                   (g.user["id"], mid, now_str()))
        starred = True
    if request.headers.get("X-Requested-With") == "fetch":
        return jsonify(ok=True, starred=starred)
    nxt = (request.form.get("next") or "").strip()
    if nxt.startswith("/") and not nxt.startswith("//"):
        return redirect(nxt)
    return redirect(referrer_or(url_for("market", mid=mid)))


def market_live_version(db, m):
    """A short fingerprint of everything the market page refreshes live. Every bet, sale, cash-out and limit-order
    fill writes a trade row, so the newest trade id plus the market row (line, status, edits) and the viewer's
    balance cover it. The page polls with it and gets an empty 204 while nothing has changed."""
    uid = g.user["id"] if g.get("user") else None
    row = db.execute(
        "SELECT (SELECT MAX(id) FROM trades WHERE market_id = ?), (SELECT MAX(id) FROM price_history WHERE market_id = ?), "
        "(SELECT balance FROM users WHERE id = ?), "
        "(SELECT COUNT(*) || ':' || COALESCE(SUM(remaining), 0) FROM limit_orders WHERE market_id = ? AND user_id = ? "
        "AND status = 'open')", (m["id"], m["id"], uid, m["id"], uid)).fetchone()
    raw = json.dumps([list(m), list(row), uid], default=str)
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


@app.route("/market/<int:mid>")
def market(mid):
    db = get_db()
    m = db.execute("SELECT * FROM markets WHERE id = ?", (mid,)).fetchone()
    if m is None:
        abort(404)
    g.live_version = market_live_version(db, m)
    if request.headers.get("X-Live") and request.headers.get("X-Live-Version") == g.live_version:
        # the page's own 5-second refresh, and nothing has changed: skip building the page
        return "", 204, {"X-Live-Version": g.live_version, "Cache-Control": "no-store"}
    b = bundle(db, m)
    trend = price_trends(db, [mid]).get(mid) if b["state"] not in ("resolved", "cancelled") else None
    history = [{"t": r["created_at"], "p": json.loads(r["prices"])}
               for r in db.execute("SELECT * FROM price_history WHERE market_id = ? ORDER BY id", (mid,))]
    trades = db.execute(
        "SELECT t.*, u.username, u.is_admin, o.label FROM trades t JOIN users u ON u.id = t.user_id "
        "JOIN outcomes o ON o.id = t.outcome_id WHERE t.market_id = ? ORDER BY t.id DESC LIMIT 25", (mid,)).fetchall()
    clarifications = db.execute("SELECT * FROM clarifications WHERE market_id = ? ORDER BY id", (mid,)).fetchall()
    disputes, proposer, can_dispute = [], None, False
    if m["proposed_outcome_id"] is not None and m["status"] == "open":
        disputes = open_disputes(db, mid)
        row = db.execute("SELECT username FROM users WHERE id = ?", (m["proposed_by"],)).fetchone()
        proposer = row["username"] if row else None
        if g.user:
            traded = db.execute("SELECT 1 FROM trades WHERE user_id = ? AND market_id = ? LIMIT 1",
                                (g.user["id"], mid)).fetchone()
            can_dispute = bool(traded) and not any(d["user_id"] == g.user["id"] for d in disputes)
    is_admin = bool(g.user and g.user["is_admin"])
    comments = []
    for c in db.execute("SELECT c.*, u.username FROM comments c JOIN users u ON u.id = c.user_id "
                        "WHERE c.market_id = ? ORDER BY c.id DESC", (mid,)).fetchall():
        c = dict(c)
        if c["hidden"] and not is_admin:
            c["body"] = None  # a hidden comment's text is never sent to non-admins
        c["can_moderate"] = is_admin and (c["user_id"] == g.user["id"] or can_manage(c["user_id"]))
        comments.append(c)
    commenting_off = bool(g.user and db.execute("SELECT 1 FROM comment_mutes WHERE user_id = ?",
                                                (g.user["id"],)).fetchone())
    my_positions = []
    # Everyone's holdings, public like the trade list: per outcome, largest first. Open markets show what each
    # holding would sell for now; resolved ones what it paid.
    holders = []
    if b["m"]["status"] != "cancelled":
        q = [o["shares"] for o in b["outcomes"]]
        for side in ("for", "against"):  # bets against an outcome (multiple-choice markets) get their own groups
            for i, o in enumerate(b["outcomes"]):
                rows = db.execute(
                    "SELECT p.user_id, p.shares, p.cost, u.username, u.is_admin FROM positions p "
                    "JOIN users u ON u.id = p.user_id WHERE p.outcome_id = ? AND COALESCE(p.side, 'for') = ? "
                    "AND p.shares >= 0.005 ORDER BY p.shares DESC, u.username", (o["id"], side)).fetchall()
                if not rows:
                    continue
                won = (o["id"] != b["m"]["resolved_outcome_id"]) if side == "against" \
                    else (o["id"] == b["m"]["resolved_outcome_id"])
                sell = lmsr.sell_against_value if side == "against" else lmsr.sell_value
                people = []
                for r in rows:
                    if b["m"]["status"] == "resolved":
                        value = r["shares"] if won else 0.0
                    else:
                        value = sell(q, b["m"]["b"], i, r["shares"])
                    people.append({"username": r["username"], "is_admin": r["is_admin"], "user_id": r["user_id"],
                                   "shares": r["shares"], "cost": r["cost"], "value": value})
                holders.append({"outcome": o, "label": ("Against " if side == "against" else "") + o["label"],
                                "won": b["m"]["status"] == "resolved" and won,
                                "people": people, "total": sum(x["shares"] for x in people)})
    if g.user:
        by_id = {o["id"]: o for o in b["outcomes"]}
        q = [o["shares"] for o in b["outcomes"]]
        index = {o["id"]: i for i, o in enumerate(b["outcomes"])}
        for p in db.execute(
                "SELECT p.* FROM positions p JOIN outcomes o ON o.id = p.outcome_id "
                "WHERE p.user_id = ? AND o.market_id = ? ORDER BY o.position, p.side DESC", (g.user["id"], mid)):
            o = by_id[p["outcome_id"]]
            pside = p["side"] or "for"
            # Resolved markets pay 1 per winning share; otherwise show what the shares would sell for now.
            if b["m"]["status"] == "resolved":
                won = (o["id"] != b["m"]["resolved_outcome_id"]) if pside == "against" else (o["id"] == b["m"]["resolved_outcome_id"])
                value = p["shares"] if won else 0.0
            elif b["m"]["status"] == "cancelled":
                won = False
                value = 0.0
            else:
                won = False
                value = (lmsr.sell_against_value(q, b["m"]["b"], index[p["outcome_id"]], p["shares"])
                         if pside == "against"
                         else lmsr.sell_value(q, b["m"]["b"], index[p["outcome_id"]], p["shares"]))
            my_positions.append({"outcome": o, "side": pside, "display_label": side_label(o["label"], pside),
                                 "shares": p["shares"], "cost": p["cost"], "value": value, "won": won,
                                 "bonus": 0.0,
                                 "est_bonus": (estimated_bonus(db, mid, p["outcome_id"], g.user["id"])
                                               if b["m"]["status"] == "open" and pside == "for" else 0.0)})
        if b["m"]["status"] == "resolved":  # the leftover-pot bonus belongs with the winning position
            bonus = leftover_bonus(db, g.user["id"], mid)
            for p in my_positions:
                if p["won"]:
                    p["bonus"] = bonus
                    p["value"] += bonus
                    break
    my_limit_orders = []
    if g.user:
        by_id = {o["id"]: o for o in b["outcomes"]}
        for lo in db.execute(
            "SELECT * FROM limit_orders WHERE user_id = ? AND market_id = ? AND status = 'open' ORDER BY id DESC",
            (g.user["id"], mid),
        ).fetchall():
            o = by_id.get(lo["outcome_id"])
            if o:
                lo_side = (lo["side"] if "side" in lo.keys() else None) or "for"
                cur_p = (1.0 - o["price"]) if lo_side == "against" else o["price"]
                my_limit_orders.append({
                    **dict(lo), "side": lo_side, "label": side_label(o["label"], lo_side),
                    "current_price": cur_p,
                    "target_line_text": (ou_text(lo["target_line"], m["ou_unit"])
                                         if lo["target_line"] is not None else None),
                })
    my_line_bets = []
    all_line_bets = []
    if b["moving_line"]:
        lb_rows = db.execute(
            "SELECT lb.*, u.username, u.is_admin FROM line_bets lb JOIN users u ON u.id = lb.user_id "
            "WHERE lb.market_id = ? ORDER BY CASE WHEN lb.status = 'open' THEN 0 ELSE 1 END, lb.id DESC",
            (mid,),
        ).fetchall()
        for lb in lb_rows:
            cashout = (quote_moving_line_cashout(m, lb, move_line=True)
                       if lb["status"] == "open" and b["state"] == "open" else None)
            if cashout is not None:
                cashout["new_line_text"] = line_text(cashout["new_line"], m["ou_unit"])
            item = {
                **dict(lb),
                "line_text": line_text(lb["locked_line"], m["ou_unit"],
                                   m["ou_result"] if m["status"] == "resolved" else None),
                "cashout": cashout,
                "max_payout": cents(2.0 * lb["stake"]),
            }
            if lb["status"] == "open" or b["m"]["status"] == "resolved":
                all_line_bets.append(item)
            if g.user and lb["user_id"] == g.user["id"]:
                my_line_bets.append(item)
    block_reason = trade_block_reason(db, g.user["id"], mid) if g.user else None
    blocked, all_users = [], []
    if g.user and g.user["is_admin"]:
        blocked = db.execute("SELECT u.id, u.username FROM market_blocks mb JOIN users u ON u.id = mb.user_id "
                             "WHERE mb.market_id = ? ORDER BY u.username", (mid,)).fetchall()
        all_users = [r["username"] for r in db.execute("SELECT username FROM users ORDER BY username")]
    creator = creator_name(db, m)
    my_entry_fee = entry_fee_due(db, m, g.user["id"]) if g.user else \
        (ENTRY_FEE if creator or is_lottery_market(db, m) else 0.0)
    pick = request.args.get("pick", type=int)
    lottery_info = None
    ld = db.execute("SELECT * FROM lottery_draws WHERE market_id = ? LIMIT 1", (mid,)).fetchone()
    if ld is not None:
        # No ticket count here: how many of the 336 tickets are sold is exactly the chance of a jackpot, which
        # would give away this market's answer.
        lottery_info = {"draw": ld, "code": format_lottery_code(ld["winning_code"]) if ld["winning_code"] else ""}
    is_starred = bool(g.user and db.execute(
        "SELECT 1 FROM market_stars WHERE user_id = ? AND market_id = ?", (g.user["id"], mid)).fetchone())
    resp = make_response(render_template("market.html", b=b, history=history, trades=trades, comments=comments,
                           trend=trend, pick=pick if pick in {o["id"] for o in b["outcomes"]} else None,
                           my_positions=my_positions, my_limit_orders=my_limit_orders, block_reason=block_reason,
                           my_line_bets=my_line_bets, all_line_bets=all_line_bets, is_starred=is_starred,
                           holders=holders, holder_count=len({x["user_id"] for h in holders for x in h["people"]}),
                           creator=creator, my_entry_fee=my_entry_fee, lottery_info=lottery_info,
                           late_t=late_multiplier(m) if b["state"] == "open" else 0.0,
                           blocked=blocked, all_users=all_users, clarifications=clarifications,
                           disputes=disputes, proposer=proposer, can_dispute=can_dispute,
                           commenting_off=commenting_off, comments_off_text=COMMENTS_OFF,
                           reopen_default=(datetime.now() + timedelta(days=1)).strftime("%Y-%m-%dT%H:%M"),
                           stock_ticker_default=m["stock_ticker"] or guess_ticker(m["question"]),
                           stock_date_default=m["stock_date"] or earliest_price_date(parse_dt(m["closes_at"])).isoformat()))
    resp.headers["X-Live-Version"] = g.live_version
    return resp


@app.post("/market/<int:mid>/dispute")
@login_required
def dispute(mid):
    if rate_limited(("dispute", g.user["id"]), 10, 3600):
        flash("Too many disputes. Try again later.", "error")
        return redirect(url_for("market", mid=mid))
    try:
        add_dispute(get_db(), g.user["id"], mid, request.form.get("reason", "").strip())
        flash("Dispute sent. The result won't finalize until an admin reviews it.", "success")
    except TradeError as e:
        flash(str(e), "error")
    return redirect(url_for("market", mid=mid))


def late_fee_table():
    """LATE_FEE_TIERS as rows for the How it works page: [(time left, T), ...], longest time first."""
    def say(d, unit):
        mins = int(d.total_seconds() // 60)
        return f"{mins // 60:g}" if unit == "hours" else f"{mins}"

    def unit_for(d):
        return "hours" if d.total_seconds() >= 3600 and d.total_seconds() % 3600 == 0 else "minutes"

    def one(d):
        u = unit_for(d)
        n = say(d, u)
        return f"{n} {u[:-1] if n == '1' else u}"

    tiers = LATE_FEE_TIERS
    rows = [(f"More than {one(tiers[-1][0])}", 0.0)]
    for (lo, _), (hi, t) in reversed(list(zip(tiers, tiers[1:]))):
        u = unit_for(hi) if unit_for(lo) == unit_for(hi) else "minutes"
        rows.append((f"{say(lo, u)}–{say(hi, u)} {u}", t))
    rows.append((f"Less than {one(tiers[0][0])}", tiers[0][1]))
    return rows


@app.route("/how-it-works")
def how_it_works():
    top = LATE_FEE_TIERS[0][1]
    return render_template("how_it_works.html", window_hours=DISPUTE_HOURS, late_rows=late_fee_table(),
                           LOAN_MAX_ACTIVE=LOAN_MAX_ACTIVE, LOAN_GRACE_DAYS=LOAN_GRACE_DAYS,
                           late_top=top, late_example=cents(LATE_FEE_RATE * 100 * 0.25 * top),
                           late_first_limit=late_fee_table()[-1][0].replace("Less than ", ""),
                           snipe_example=cents(LATE_SNIPE_RATE * 100 * 0.95 * 0.95 * top),
                           snipe_old=cents(LATE_FEE_RATE * 100 * 0.95 * 0.05 * top),
                           INCOME_TAX_BRACKETS=INCOME_TAX_BRACKETS, INCOME_TAX_REBATE_SHARE=INCOME_TAX_REBATE_SHARE,
                           tax_example=income_tax_due(20000))


@app.post("/market/<int:mid>/trade")
@login_required
def trade(mid):
    db = get_db()
    action = request.form.get("action")
    mkt = db.execute("SELECT * FROM markets WHERE id = ?", (mid,)).fetchone()
    if is_moving_line(mkt) and action == "sell":
        if any(rate_limited(("trade", g.user["id"], window), limit, window) for limit, window in TRADE_LIMITS):
            log_event("trade_throttled", detail=f"market {mid}")
            flash("You're trading too fast. Wait a minute and try again.", "error")
            return redirect(url_for("market", mid=mid))
        try:
            bet_id = int(request.form.get("bet_id", "0"))
            bet = db.execute("SELECT market_id FROM line_bets WHERE id = ?", (bet_id,)).fetchone()
            if bet is None or bet["market_id"] != mid:
                raise TradeError("Pick one of your open bets to sell.")
            flash(cashout_line_bet(db, g.user["id"], bet_id, read_min_net()), "success")
            session["celebrate"] = {"kind": "sell", "from": g.user["balance"], "color": "--no"}
        except (ValueError, TradeError) as e:
            flash(str(e) or "Pick one of your open bets to sell.", "error")
        return redirect(url_for("market", mid=mid))
    try:
        outcome_id = int(request.form["outcome_id"])
        value = float(request.form.get("value", ""))
        if not math.isfinite(value):
            raise ValueError
    except (KeyError, ValueError):
        flash("Pick an outcome and enter a valid number.", "error")
        return redirect(url_for("market", mid=mid))
    try:
        min_out = request.form.get("min_out", "").strip()
        min_out = float(min_out) if min_out else None
        if min_out is not None and (not math.isfinite(min_out) or min_out < 0):
            min_out = None
    except ValueError:
        min_out = None
    if any(rate_limited(("trade", g.user["id"], window), limit, window) for limit, window in TRADE_LIMITS):
        log_event("trade_throttled", detail=f"market {mid}")
        flash("You're trading too fast. Wait a minute and try again.", "error")
        return redirect(url_for("market", mid=mid))
    try:
        side = normalize_side(request.form.get("side"))
        if side is None:
            raise TradeError("Unknown side.")
        order_type = (request.form.get("order_type") or "market").strip().lower()
        fee_due = bool(mkt) and entry_fee_due(db, mkt, g.user["id"]) > 0
        if is_moving_line(mkt):
            outs = get_outcomes(db, mid)
            ids = [o["id"] for o in outs]
            if outcome_id not in ids:
                raise TradeError("Unknown outcome.")
            ml_side = "over" if outcome_id == outs[0]["id"] else "under"
            if order_type == "limit":
                try:
                    target_line = float(request.form.get("target_line", "").replace(",", "").strip())
                    if not math.isfinite(target_line):
                        raise ValueError
                except ValueError:
                    raise TradeError("Enter a valid target line.")
                flash(place_line_limit_order(db, g.user["id"], mid, outcome_id, value, target_line), "success")
                if fee_due and entry_fee_due(db, mkt, g.user["id"]) == 0:
                    rescore(db, g.user["id"], mkt["created_by"])
            else:
                try:
                    wl = request.form.get("worst_line", "").strip()
                    worst_line = float(wl) if wl else None
                    if worst_line is not None and not math.isfinite(worst_line):
                        worst_line = None
                except ValueError:
                    worst_line = None
                flash(execute_line_bet(db, g.user["id"], mid, ml_side, value, worst_line=worst_line), "success")
                if fee_due:
                    rescore(db, g.user["id"], mkt["created_by"])
                session["celebrate"] = {"kind": "buy", "from": g.user["balance"],
                                        "color": "--yes" if ml_side == "over" else "--no"}
        elif order_type == "limit":
            try:
                limit_pct = float(request.form.get("limit_pct", ""))
                if not math.isfinite(limit_pct):
                    raise ValueError
            except ValueError:
                raise TradeError("Enter a valid limit percentage between 1% and 99%.")
            flash(place_limit_order(db, g.user["id"], mid, outcome_id, action, value, limit_pct / 100.0, side=side), "success")
            if fee_due and entry_fee_due(db, mkt, g.user["id"]) == 0:
                rescore(db, g.user["id"], mkt["created_by"])
        else:
            flash(execute_trade(db, g.user["id"], mid, outcome_id, action, value, min_out, side=side), "success")
            if fee_due:  # paid an entry fee to the market's creator: money moving between linked accounts is a signal
                rescore(db, g.user["id"], mkt["created_by"])
            # the next page plays a short animation: confetti in the outcome's colour, the balance ticking over
            m = db.execute("SELECT ou_line FROM markets WHERE id = ?", (mid,)).fetchone()
            labels = [o["label"] for o in get_outcomes(db, mid)]
            ids = [o["id"] for o in get_outcomes(db, mid)]
            idx = ids.index(outcome_id) if outcome_id in ids else 0
            binary = is_binary(labels) or (m is not None and m["ou_line"] is not None)
            color = "--no" if side == "against" else (("--yes" if idx == 0 else "--no") if binary else f"--c{idx}")
            session["celebrate"] = {"kind": "buy" if action == "buy" else "sell", "from": g.user["balance"],
                                    "color": color}
    except TradeError as e:
        flash(str(e), "error")
    return redirect(url_for("market", mid=mid))


def read_min_net():
    """The cash-out amount the page showed (sent with the form), or None."""
    try:
        v = float(request.form.get("min_net", ""))
        return v if math.isfinite(v) else None
    except ValueError:
        return None


@app.post("/line-bets/<int:bid>/cashout")
@login_required
def cashout_line_bet_route(bid):
    db = get_db()
    bet = db.execute("SELECT market_id FROM line_bets WHERE id = ?", (bid,)).fetchone()
    try:
        msg = cashout_line_bet(db, g.user["id"], bid, read_min_net())
        flash(msg, "success")
    except TradeError as e:
        flash(str(e), "error")
    nxt = (request.form.get("next") or "").strip()
    if nxt.startswith("/") and not nxt.startswith("//"):
        return redirect(nxt)
    if bet:
        return redirect(url_for("market", mid=bet["market_id"]))
    return redirect(url_for("portfolio"))


@app.post("/market/<int:mid>/cashout-position")
@login_required
def cashout_position_route(mid):
    if any(rate_limited(("trade", g.user["id"], window), limit, window) for limit, window in TRADE_LIMITS):
        log_event("trade_throttled", detail=f"market {mid}")
        flash("You're trading too fast. Wait a minute and try again.", "error")
        return redirect(url_for("market", mid=mid))
    db = get_db()
    try:
        outcome_id = int(request.form["outcome_id"])
        side = normalize_side(request.form.get("side"))
        if side is None:
            raise TradeError("Unknown side.")
        pos = db.execute(
            "SELECT shares FROM positions WHERE user_id = ? AND outcome_id = ? AND side = ?",
            (g.user["id"], outcome_id, side),
        ).fetchone()
        if pos is None or pos["shares"] <= 1e-6:
            raise TradeError("You don't have any shares in that position to cash out.")
        flash(execute_trade(db, g.user["id"], mid, outcome_id, "sell", pos["shares"], side=side), "success")
        session["celebrate"] = {"kind": "sell", "from": g.user["balance"], "color": "--no"}
    except (KeyError, ValueError, TradeError) as e:
        flash(str(e) or "Could not cash out that position.", "error")
    nxt = (request.form.get("next") or "").strip()
    if nxt.startswith("/") and not nxt.startswith("//"):
        return redirect(nxt)
    return redirect(url_for("market", mid=mid))


COMMENTS_OFF = "An admin has turned off commenting for your account."


@app.post("/market/<int:mid>/comment")
@login_required
def comment(mid):
    body = request.form.get("body", "").strip()
    if not body:
        flash("Comment can't be empty.", "error")
    elif len(body) > 500:
        flash("Keep comments under 500 characters.", "error")
    elif get_db().execute("SELECT 1 FROM comment_mutes WHERE user_id = ?", (g.user["id"],)).fetchone():
        flash(COMMENTS_OFF, "error")
    elif rate_limited(("comment", g.user["id"]), 10, 60):
        flash("You're commenting too fast. Wait a minute and try again.", "error")
    elif get_db().execute("SELECT 1 FROM markets WHERE id = ?", (mid,)).fetchone():
        get_db().execute("INSERT INTO comments (market_id, user_id, body, created_at) VALUES (?, ?, ?, ?)",
                         (mid, g.user["id"], body, now_str()))
    return redirect(url_for("market", mid=mid) + "#discussion")


@app.get("/api/quote")
def quote():
    """Preview a trade without making it."""
    db = get_db()
    try:
        mid = int(request.args["market"])
        oid = int(request.args["outcome"])
        value = float(request.args["value"])
        action = request.args["action"]
        side = normalize_side(request.args.get("side"))
        if side is None or not math.isfinite(value) or value <= 0:
            raise ValueError
    except (KeyError, ValueError):
        return jsonify(ok=False)
    m = db.execute("SELECT * FROM markets WHERE id = ?", (mid,)).fetchone()
    if m is None or market_state(m) != "open":
        return jsonify(ok=False, error="This market is no longer accepting bets.")
    outs = get_outcomes(db, mid)
    ids = [o["id"] for o in outs]
    if oid not in ids:
        return jsonify(ok=False, error="Unknown outcome.")
    i = ids.index(oid)
    if is_moving_line(m):
        ml_side = "over" if i == 0 else "under"
        balance = None
        try:
            if g.user:
                block = trade_block_reason(db, g.user["id"], mid) or overdue_block(db, g.user["id"])
                if block:
                    raise TradeError(block)
                balance = g.user["balance"]
                fee = entry_fee_due(db, m, g.user["id"])
            else:
                fee = ENTRY_FEE if (m["created_by"] is not None or is_lottery_market(db, m)) else 0.0
            q = quote_moving_line_bet(m, ml_side, value, balance=balance, fee=fee)
        except TradeError as e:
            return jsonify(ok=False, error=str(e))
        late_to = creator_name(db, m) if m["created_by"] is not None and not (g.user and g.user["id"] == m["created_by"]) else None
        return jsonify(
            ok=True, moving_line=True, side=ml_side, shares=q["shares"], coins=q["stake"],
            entry_fee=q["fee"], creator=fee_payee_name(db, m) if q["fee"] else creator_name(db, m),
            late_fee=q["late"], late_multiplier=late_multiplier(m), late_fee_to=late_to,
            current_line=q["current_line"], locked_line=q["locked_line"], new_line=q["new_line"],
            locked_text=line_text(q["locked_line"], m["ou_unit"]),
            new_text=line_text(q["new_line"], m["ou_unit"]),
            avg_price=0.5, new_price=0.5, est_bonus=0.0, unwind=None, buy=None,
        )
    balance = held = None  # logged-out visitors still get a price preview
    opp_held = 0.0
    try:
        if g.user:
            block = trade_block_reason(db, g.user["id"], mid) or (overdue_block(db, g.user["id"]) if action == "buy" else None)
            if block:
                raise TradeError(block)
            pos = db.execute("SELECT shares FROM positions WHERE user_id = ? AND outcome_id = ? AND side = ?",
                             (g.user["id"], oid, side)).fetchone()
            opp_pos = db.execute("SELECT shares FROM positions WHERE user_id = ? AND outcome_id = ? AND side = ?",
                                 (g.user["id"], oid, opposite_side(side))).fetchone()
            balance = g.user["balance"]
            held = pos["shares"] if pos else 0.0
            opp_held = opp_pos["shares"] if opp_pos else 0.0
            fee = entry_fee_due(db, m, g.user["id"]) if action == "buy" else 0.0
        else:
            fee = ENTRY_FEE if action == "buy" and (m["created_by"] is not None or is_lottery_market(db, m)) else 0.0
        plan = plan_trade(m, outs, i, action, value, side=side, balance=balance, held=held, opp_held=opp_held, fee=fee)
    except TradeError as e:
        return jsonify(ok=False, error=str(e))
    sell_leg, buy_leg = plan["sell_leg"], plan["buy_leg"]
    late_to = creator_name(db, m) if m["created_by"] is not None and not (g.user and g.user["id"] == m["created_by"]) else None
    if action == "buy":
        shares = buy_leg["shares"] if buy_leg else 0.0
        coins = buy_leg["coins"] if buy_leg else 0.0
        entry_f = buy_leg["fee"] if buy_leg else 0.0
        late = cents((buy_leg["late"] if buy_leg else 0.0) + (sell_leg["late"] if sell_leg else 0.0))
        est_bonus = 0.0
        if buy_leg and side == "for":
            who = g.user["id"] if g.user else "visitor"
            est_bonus = estimated_bonus(db, mid, oid, who, (who, oid, shares, coins))
        return jsonify(
            ok=True, side=side, shares=round(shares, 4), coins=coins, entry_fee=entry_f,
            creator=fee_payee_name(db, m) if fee else creator_name(db, m), late_fee=late, late_multiplier=late_multiplier(m),
            late_fee_to=late_to, est_bonus=est_bonus,
            avg_price=(coins / shares) if shares else 0,
            new_price=plan["new_price"],
            unwind=({
                "side": sell_leg["side"], "shares": round(sell_leg["shares"], 4),
                "coins": sell_leg["coins"], "late_fee": sell_leg["late"],
            } if sell_leg else None),
            buy=({
                "side": buy_leg["side"], "shares": round(buy_leg["shares"], 4),
                "coins": buy_leg["coins"], "late_fee": buy_leg["late"], "entry_fee": buy_leg["fee"],
            } if buy_leg else None),
        )
    shares, coins, late = sell_leg["shares"], sell_leg["coins"], sell_leg["late"]
    return jsonify(ok=True, side=side, shares=round(shares, 4), coins=coins, entry_fee=0.0,
                   creator=fee_payee_name(db, m) if fee else creator_name(db, m), late_fee=late, late_multiplier=late_multiplier(m),
                   late_fee_to=late_to, est_bonus=0.0,
                   avg_price=coins / shares if shares else 0,
                   new_price=plan["new_price"], unwind=None, buy=None)


# ---------------------------------------------------------------- routes: people

@app.route("/portfolio")
@login_required
def portfolio():
    db = get_db()
    uid = g.user["id"]
    rows = db.execute(
        "SELECT p.*, o.label, o.market_id, m.question FROM positions p "
        "JOIN outcomes o ON o.id = p.outcome_id JOIN markets m ON m.id = o.market_id "
        "WHERE p.user_id = ? ORDER BY m.closes_at", (uid,)).fetchall()
    # every market this page shows, built in a few queries instead of a couple per market
    need = list({r["market_id"] for r in rows} | {r["market_id"] for r in db.execute(
        "SELECT market_id FROM limit_orders WHERE user_id = ? AND status = 'open'", (uid,))})
    bundles = {}
    if need:
        bundles = {b["m"]["id"]: b for b in bundle_many(db, db.execute(
            f"SELECT * FROM markets WHERE id IN ({','.join('?' * len(need))})", need).fetchall())}
    bonus_credited = set()
    active, settled = [], []
    for r in rows:
        if r["market_id"] not in bundles:
            m = db.execute("SELECT * FROM markets WHERE id = ?", (r["market_id"],)).fetchone()
            bundles[r["market_id"]] = bundle(db, m)
        b = bundles[r["market_id"]]
        outs = b["outcomes"]
        i = next(k for k, o in enumerate(outs) if o["id"] == r["outcome_id"])
        pside = r["side"] or "for"
        price = (1.0 - outs[i]["price"]) if pside == "against" else outs[i]["price"]
        if b["m"]["status"] == "open":  # open or awaiting result: value = what the shares would sell for now
            q = [o["shares"] for o in outs]
            value = (lmsr.sell_against_value(q, b["m"]["b"], i, r["shares"])
                     if pside == "against" else lmsr.sell_value(q, b["m"]["b"], i, r["shares"]))
            won = False
        elif b["m"]["status"] == "cancelled":
            value = 0.0  # refunded when the market was cancelled
            won = False
        else:
            won = (r["outcome_id"] != b["m"]["resolved_outcome_id"]) if pside == "against" else (r["outcome_id"] == b["m"]["resolved_outcome_id"])
            value = r["shares"] if won else 0.0
        bonus = 0.0
        if b["m"]["status"] == "resolved" and won and r["market_id"] not in bonus_credited:
            bonus = leftover_bonus(db, uid, r["market_id"])
            bonus_credited.add(r["market_id"])
        refund = None
        if b["m"]["status"] == "cancelled":
            refund = cents(max(db.execute("SELECT COALESCE(SUM(amount), 0) FROM trades WHERE user_id = ? AND market_id = ?",
                                          (uid, r["market_id"])).fetchone()[0], 0.0))
        item = {"r": r, "b": b, "side": pside, "display_label": side_label(r["label"], pside),
                "price": price, "value": value + bonus, "bonus": bonus, "refund": refund, "won": won}
        (active if b["m"]["status"] == "open" else settled).append(item)
    settled.sort(key=lambda i: i["b"]["m"]["resolved_at"] or "", reverse=True)
    trades = db.execute(
        "SELECT t.*, o.label, m.question FROM trades t JOIN outcomes o ON o.id = t.outcome_id "
        "JOIN markets m ON m.id = t.market_id WHERE t.user_id = ? ORDER BY t.id DESC LIMIT 30", (uid,)).fetchall()
    worth = net_worths(db)[uid]
    # Joint per-market value, so the KPI matches net worth even when someone holds several outcomes of a market.
    invested = sum(open_book_values(db, uid).get(uid, {}).values())
    loan_totals = db.execute(
        "SELECT COALESCE(SUM(CASE WHEN status = 'active' AND borrower_id = ? THEN owed END), 0) AS owe, "
        "COALESCE(SUM(CASE WHEN status = 'active' AND lender_id = ? THEN owed END), 0) AS owed, "
        "COALESCE(SUM(CASE WHEN status = 'offered' AND lender_id = ? THEN principal END), 0) AS held "
        "FROM loans", (uid, uid, uid)).fetchone()
    lo_rows = db.execute(
        "SELECT lo.*, o.label, m.question FROM limit_orders lo "
        "JOIN outcomes o ON o.id = lo.outcome_id JOIN markets m ON m.id = lo.market_id "
        "WHERE lo.user_id = ? AND lo.status = 'open' ORDER BY lo.id DESC", (uid,)).fetchall()
    limit_orders = []
    for lo in lo_rows:
        if lo["market_id"] not in bundles:
            m = db.execute("SELECT * FROM markets WHERE id = ?", (lo["market_id"],)).fetchone()
            bundles[lo["market_id"]] = bundle(db, m)
        b = bundles[lo["market_id"]]
        o = next((x for x in b["outcomes"] if x["id"] == lo["outcome_id"]), None)
        lo_side = (lo["side"] if "side" in lo.keys() else None) or "for"
        cur_p = ((1.0 - o["price"]) if lo_side == "against" else o["price"]) if o else 0.0
        limit_orders.append({
            **dict(lo),
            "side": lo_side,
            "label": side_label(lo["label"], lo_side),
            "current_price": cur_p,
            "state": b["state"],
            "moving_line": b["moving_line"],
            "target_line_text": (ou_text(lo["target_line"], b["m"]["ou_unit"])
                                 if lo["target_line"] is not None else None),
        })
    active_line_bets, settled_line_bets = [], []
    lb_all = db.execute(
        "SELECT lb.*, m.question FROM line_bets lb JOIN markets m ON m.id = lb.market_id "
        "WHERE lb.user_id = ? ORDER BY lb.id DESC", (uid,)
    ).fetchall()
    for lb in lb_all:
        if lb["market_id"] not in bundles:
            m_row = db.execute("SELECT * FROM markets WHERE id = ?", (lb["market_id"],)).fetchone()
            bundles[lb["market_id"]] = bundle(db, m_row)
        b = bundles[lb["market_id"]]
        cashout = (quote_moving_line_cashout(b["m"], lb, move_line=True)
                   if lb["status"] == "open" and b["state"] == "open" else None)
        item = {
            **dict(lb), "b": b,
            "line_text": line_text(lb["locked_line"], b["m"]["ou_unit"],
                                   b["m"]["ou_result"] if b["m"]["status"] == "resolved" else None),
            "cashout": cashout,
            "max_payout": cents(2.0 * lb["stake"]),
        }
        (active_line_bets if lb["status"] == "open" else settled_line_bets).append(item)
    return render_template("portfolio.html", emp=employment_summary(db, g.user["id"], with_today=True), active=active, settled=settled, trades=trades, worth=worth,
                           invested=invested,
                           rows_total=sum(i["value"] for i in active) + sum(
                               (lb["cashout"]["net"] if lb["cashout"] else 0.0) for lb in active_line_bets),
                           loan_totals=loan_totals, limit_orders=limit_orders,
                           active_line_bets=active_line_bets, settled_line_bets=settled_line_bets)


@app.post("/limit-orders/<int:oid>/cancel")
@login_required
def cancel_limit_order_route(oid):
    db = get_db()
    if cancel_limit_order(db, g.user["id"], oid):
        flash("Limit order cancelled.", "success")
    else:
        flash("Limit order not found or already closed.", "error")
    nxt = (request.form.get("next") or "").strip()
    if nxt.startswith("/") and not nxt.startswith("//"):
        return redirect(nxt)
    return redirect(url_for("portfolio"))


@app.post("/limit-orders/cancel-all")
@login_required
def cancel_all_limit_orders_route():
    db = get_db()
    n = cancel_all_limit_orders(db, g.user["id"])
    if n:
        flash(f"Cancelled {n} open limit order{'s' if n != 1 else ''}.", "success")
    else:
        flash("You have no open limit orders to cancel.", "info")
    return redirect(url_for("portfolio"))


ACTIVITY_FILTERS = {
    "": None,
    "trades": ("buy", "sell"),
    "results": ("payout", "loss", "refund"),
    "fees": ("fee", "earning", "tax"),
    "other": ("signup", "bonus", "admin", "loan", "lottery", "casino", "bracket"),
}


FEED_PAGE = 100


@app.route("/activity")
def activity():
    """Every trade anyone has made, newest first. Filter with ?show=buys|sells, ?trader=name, ?market=id;
    page back with ?before=<id>."""
    db = get_db()
    show = request.args.get("show", "")
    trader = request.args.get("trader", "").strip()
    try:
        market_id = int(request.args.get("market", "") or 0) or None
        before = int(request.args.get("before", "") or 0) or None
    except ValueError:
        abort(404)
    where, args = ["a.kind IN ('buy', 'sell')"], []
    if show in ("buys", "sells"):
        where.append("a.kind = ?")
        args.append(show[:-1])
    if trader:
        where.append("u.username = ?")
        args.append(trader)
    if market_id:
        where.append("a.market_id = ?")
        args.append(market_id)
    totals = db.execute(
        "SELECT COUNT(*) AS n, COALESCE(SUM(ABS(a.amount)), 0) AS volume, COUNT(DISTINCT a.user_id) AS traders "
        f"FROM activity a JOIN users u ON u.id = a.user_id WHERE {' AND '.join(where)}", args).fetchone()
    if before:
        where.append("a.id < ?")
        args.append(before)
    rows = db.execute(
        "SELECT a.*, u.username, (m.id IS NOT NULL) AS market_exists FROM activity a "
        "JOIN users u ON u.id = a.user_id LEFT JOIN markets m ON m.id = a.market_id "
        f"WHERE {' AND '.join(where)} ORDER BY a.id DESC LIMIT ?", args + [FEED_PAGE + 1]).fetchall()
    more = len(rows) > FEED_PAGE
    rows = rows[:FEED_PAGE]
    market_title = None
    if market_id:
        hit = db.execute("SELECT market_title FROM activity WHERE market_id = ? LIMIT 1", (market_id,)).fetchone()
        market_title = hit["market_title"] if hit else f"market #{market_id}"
    return render_template("activity.html", rows=rows, totals=totals, show=show, trader=trader,
                           market_id=market_id, market_title=market_title,
                           older=rows[-1]["id"] if more and rows else None)


@app.route("/activity/mine")
@login_required
def balance_history():
    """Everything that changed a user's balance, newest first. Admins can view anyone's with ?user=name."""
    db = get_db()
    target = g.user
    name = request.args.get("user", "").strip()
    if name and g.user["is_admin"]:
        target = db.execute("SELECT * FROM users WHERE username = ?", (name,)).fetchone()
        if target is None:
            abort(404)
    show = request.args.get("show", "")
    kinds = ACTIVITY_FILTERS.get(show)
    where, args = "a.user_id = ?", [target["id"]]
    if kinds:
        where += f" AND a.kind IN ({','.join('?' * len(kinds))})"
        args += list(kinds)
    rows = db.execute(
        "SELECT a.*, (m.id IS NOT NULL) AS market_exists FROM activity a LEFT JOIN markets m ON m.id = a.market_id "
        f"WHERE {where} ORDER BY a.id DESC LIMIT 300", args).fetchall()
    totals = {r["kind"]: r["total"] for r in db.execute(
        "SELECT kind, SUM(amount) AS total FROM activity WHERE user_id = ? GROUP BY kind", (target["id"],))}
    return render_template("balance_history.html", rows=rows, target=target, show=show, totals=totals,
                           viewing_other=target["id"] != g.user["id"])


def compute_weekly_stats(db, worth_map=None, users_rows=None):
    """Last-7-days leaderboard highlights: biggest weekly winner, biggest weekly loser, and biggest degen
    (most total money wagered in the casino + spent on lottery tickets). Persists each earned weekly award
    in `user_weekly_awards` so winners unlock their exclusive title / name color / PFP."""
    cutoff = (datetime.now() - timedelta(days=7)).strftime("%Y-%m-%d %H:%M:%S")
    if worth_map is None:
        worth_map = net_worths(db)
    if users_rows is None:
        users_rows = db.execute(
            "SELECT u.id, u.username, u.balance, u.created_at, u.email_verified, u.profile_title, "
            "u.profile_avatar, u.profile_name_color FROM users u WHERE u.held = 0"
        ).fetchall()
    else:
        # Ensure created_at is available
        created_map = {r["id"]: r["created_at"] for r in db.execute("SELECT id, created_at FROM users WHERE held = 0")}
        users_rows = [{**dict(u), "created_at": created_map.get(u["id"], "")} for u in users_rows]

    # Latest cash balance before cutoff per user
    pre_bal = {}
    for r in db.execute("SELECT user_id, balance_after FROM activity WHERE created_at <= ? ORDER BY id ASC", (cutoff,)):
        if r["balance_after"] is not None:
            pre_bal[r["user_id"]] = float(r["balance_after"])
    # Cost of open positions/line bets opened before cutoff (so holding an old bet doesn't look like a 7-day gain)
    pre_open_cost = {}
    for r in db.execute(
        "SELECT user_id, COALESCE(SUM(stake), 0) AS s FROM line_bets "
        "WHERE status = 'open' AND created_at <= ? GROUP BY user_id", (cutoff,)
    ):
        pre_open_cost[r["user_id"]] = pre_open_cost.get(r["user_id"], 0.0) + float(r["s"])
    for r in db.execute(
        "SELECT p.user_id, COALESCE(SUM(p.cost), 0) AS s FROM positions p "
        "JOIN outcomes o ON o.id = p.outcome_id JOIN markets m ON m.id = o.market_id "
        "WHERE m.status = 'open' AND p.shares > 1e-9 AND m.created_at <= ? GROUP BY p.user_id", (cutoff,)
    ):
        pre_open_cost[r["user_id"]] = pre_open_cost.get(r["user_id"], 0.0) + float(r["s"])

    # 7-day net cash flow (used as fallback baseline for older accounts with no pre-cutoff activity)
    flow_7d = {r["user_id"]: float(r["s"]) for r in db.execute(
        "SELECT user_id, COALESCE(SUM(amount), 0) AS s FROM activity WHERE created_at >= ? GROUP BY user_id", (cutoff,)
    )}
    # 7-day degen spend: total casino bets + lottery ticket purchases
    degen = {}
    for r in db.execute("SELECT user_id, COALESCE(SUM(bet), 0) AS s FROM casino_games WHERE created_at >= ? GROUP BY user_id", (cutoff,)):
        degen[r["user_id"]] = degen.get(r["user_id"], 0.0) + float(r["s"])
    for r in db.execute("SELECT user_id, COALESCE(SUM(price), 0) AS s FROM lottery_tickets WHERE created_at >= ? GROUP BY user_id", (cutoff,)):
        degen[r["user_id"]] = degen.get(r["user_id"], 0.0) + float(r["s"])

    def _card(u, val):
        t_lbl, t_col, t_req = title_info(u["profile_title"])
        return {
            "user_id": u["id"], "username": u["username"], "value": round(val, 2),
            "avatar_key": u["profile_avatar"] or "", "name_color": name_color_class(u["profile_name_color"]),
            "title": t_lbl, "title_color": t_col, "title_req": t_req,
        }

    winner = loser = top_degen = None
    for u in users_rows:
        uid = u["id"]
        cur_w = float(worth_map.get(uid, u["balance"]))
        if uid in pre_bal:
            base_w = pre_bal[uid] + pre_open_cost.get(uid, 0.0)
        elif (u["created_at"] or "") >= cutoff:
            base_w = STARTING_BALANCE
        else:
            base_w = float(u["balance"]) - flow_7d.get(uid, 0.0) + pre_open_cost.get(uid, 0.0)
        delta = round(cur_w - base_w, 2)
        if delta > 0.01 and (winner is None or delta > winner["value"]):
            winner = _card(u, delta)
        if delta < -0.01 and (loser is None or delta < loser["value"]):
            loser = _card(u, delta)
        dg = round(degen.get(uid, 0.0), 2)
        if dg > 0.01 and (top_degen is None or dg > top_degen["value"]):
            top_degen = _card(u, dg)

    # Persist earned weekly awards so recipients unlock their exclusive cosmetics permanently
    now_s = now_str()
    awarded = False
    for key, rec in (("weekly_winner", winner), ("weekly_loser", loser), ("weekly_degen", top_degen)):
        if rec is not None:
            cur = db.execute(
                "INSERT OR IGNORE INTO user_weekly_awards (user_id, award_key, awarded_at) VALUES (?, ?, ?)",
                (rec["user_id"], key, now_s),
            )
            if cur.rowcount:
                awarded = True
    if awarded:
        db.commit()
    return {"winner": winner, "loser": loser, "degen": top_degen}


@app.route("/leaderboard")
@throttled
def leaderboard():
    db = get_db()
    worth = net_worths(db)
    counts = {r["user_id"]: r["n"] for r in db.execute("SELECT user_id, COUNT(*) AS n FROM trades GROUP BY user_id")}
    # accounts that never confirmed an email and never traded (abandoned sign-ups) aren't listed
    users = db.execute("SELECT u.id, u.username, u.balance, u.email_verified, u.profile_title, u.profile_avatar, "
                       "u.profile_name_color, c.score AS credit, c.tier AS credit_tier "
                       "FROM users u LEFT JOIN user_credit c ON c.user_id = u.id WHERE u.held = 0").fetchall()
    defaulters = {l["borrower_id"] for l in db.execute("SELECT * FROM loans WHERE status = 'active'")
                  if in_default(db, l)}
    board_by_name = {u["username"].casefold(): {"username": u["username"], "worth": worth[u["id"]],
                                                "title": title_info(u["profile_title"])[0],
                                                "title_color": title_info(u["profile_title"])[1],
                                                "title_req": title_info(u["profile_title"])[2],
                                                "avatar_key": u["profile_avatar"] or "",
                                                "name_color": name_color_class(u["profile_name_color"]),
                                                "credit": u["credit"], "credit_tier": u["credit_tier"],
                                                "defaulted": u["id"] in defaulters,
                                                "balance": u["balance"], "trades": counts.get(u["id"], 0),
                                                "is_me": g.user is not None and g.user["id"] == u["id"]}
                     for u in users if u["email_verified"] or counts.get(u["id"], 0)}
    board = sorted(board_by_name.values(), key=lambda x: -x["worth"])
    for i, row in enumerate(board, start=1):
        row["rank"] = i
    weekly = compute_weekly_stats(db, worth_map=worth, users_rows=users)
    return render_template("leaderboard.html", board=board,
                           weekly=weekly, LOAN_GRACE_DAYS=LOAN_GRACE_DAYS)


# ---------------------------------------------------------------- weekly lottery

def format_lottery_code(code):
    """'472' -> '4 – 7 – 2'."""
    return " – ".join(list(str(code or "")))


def score_lottery_ticket(code, winning_code):
    """Score a 3-digit ticket against `winning_code` (3 distinct digits from 1..8).
    Returns (tier, fixed_payout):
      - 'jackpot':   all 3 in exact order (jackpot pool calculated from remaining pot)
      - 'match1000': all 3 right numbers, wrong order
      - 'match100':  any 2 numbers in any order OR any 1 number in exact position
    The second value is the tier's share of the pot (see LOTTERY_TIER_SHARES); 0 for no prize.
      - 'none':      no prize -> Ⓜ0
    """
    if code == winning_code:
        return "jackpot", LOTTERY_TIER_SHARES["jackpot"]
    if set(code) == set(winning_code):
        return "match1000", LOTTERY_TIER_SHARES["match1000"]
    if len(set(code) & set(winning_code)) == 2 or any(a == b for a, b in zip(code, winning_code)):
        return "match100", LOTTERY_TIER_SHARES["match100"]
    return "none", 0.0


def buy_lottery_tickets(db, user_id, count):
    """Purchase `count` globally unique random 3-digit lottery tickets (priced by lottery_price_schedule) for the
    current weekly draw.
    Returns list of assigned 3-char codes. Raises TradeError on invalid/disallowed purchase."""
    if not isinstance(count, int) or count < 1:
        raise TradeError("Choose at least 1 ticket.")
    if count > LOTTERY_MAX_PER_USER:
        raise TradeError(f"You can buy at most {LOTTERY_MAX_PER_USER} tickets per week.")
    db.execute("BEGIN IMMEDIATE")
    try:
        block = overdue_block(db, user_id)
        if block:
            raise TradeError(block)
        draw = ensure_open_lottery_draw(db)
        if draw["draws_at"] <= now_str():
            raise TradeError("This week's draw is settling right now. Reload in a moment for next week's draw.")
        mine = db.execute(
            "SELECT COUNT(*) FROM lottery_tickets WHERE draw_id = ? AND user_id = ? AND status = 'open'",
            (draw["id"], user_id),
        ).fetchone()[0]
        if mine + count > LOTTERY_MAX_PER_USER:
            left_user = max(0, LOTTERY_MAX_PER_USER - mine)
            raise TradeError(
                f"You can hold at most {LOTTERY_MAX_PER_USER} tickets per week "
                + (f"(you can buy {left_user} more)." if left_user else "(you've reached this week's limit).")
            )
        taken = {
            r["code"]
            for r in db.execute(
                "SELECT code FROM lottery_tickets WHERE draw_id = ? AND status != 'cancelled'",
                (draw["id"],),
            )
        }
        available = [c for c in LOTTERY_ALL_CODES if c not in taken]
        if not available:
            raise TradeError(f"All {len(LOTTERY_ALL_CODES)} tickets for this week's lottery are sold out!")
        if count > len(available):
            raise TradeError(f"Only {len(available)} ticket{'s' if len(available) != 1 else ''} left for this week's draw.")

        prices = lottery_price_schedule(draw["pot"], mine, count, lottery_price_rate(db, user_id))
        total_cost = cents(sum(prices))
        cash = db.execute("SELECT balance FROM users WHERE id = ?", (user_id,)).fetchone()["balance"]
        if cash + EPS < total_cost:
            raise TradeError(f"You need Ⓜ{total_cost:,.2f} for {count} ticket{'s' if count != 1 else ''}, but have Ⓜ{cash:,.2f}.")
        owed = db.execute(
            "SELECT COALESCE(SUM(owed), 0) FROM loans WHERE status = 'active' AND borrower_id = ?",
            (user_id,),
        ).fetchone()[0]
        own_cash = max(0.0, cents(cash - owed))
        if own_cash + EPS < total_cost:
            raise TradeError(
                f"You can't buy lottery tickets with borrowed money (you have Ⓜ{own_cash:,.2f} of your own cash available)."
            )

        codes = secrets.SystemRandom().sample(available, count)
        now = now_str()
        db.execute("UPDATE users SET balance = ROUND(balance - ?, 2) WHERE id = ?", (total_cost, user_id))
        for code, price in zip(codes, prices):
            db.execute(
                "INSERT INTO lottery_tickets (draw_id, user_id, code, price, status, created_at) "
                "VALUES (?, ?, ?, ?, 'open', ?)",
                (draw["id"], user_id, code, price, now),
            )
        add_to_lottery_pot(db, total_cost, "ticket")
        shown = ", ".join(format_lottery_code(c) for c in codes[:5]) + (f" (+{count - 5} more)" if count > 5 else "")
        log_activity(db, user_id, "lottery", -total_cost, None,
                     f"Bought {count} lottery ticket{'s' if count != 1 else ''}: {shown}")
        db.execute("COMMIT")
        return codes
    except Exception:
        db.execute("ROLLBACK")
        raise


# ---------------------------------------------------------------- income tax
# Every Friday, just before the lottery draw, each player pays tax on what they gained that week: how far their net
# worth rose above the level they were last taxed at (users.tax_mark). Because it's a high-water mark, a week of losses
# isn't taxed and has to be won back before anything is; and it counts open bets at what they'd sell for, so holding
# instead of cashing out doesn't dodge it. Rates are marginal like a real income tax: each rate applies only to the
# part of the week's gain inside its bracket. Admin balance changes and tax rebates move the mark with them, so they
# aren't taxed. Of what's collected, INCOME_TAX_REBATE_SHARE is split equally among the poorest active players and the
# rest goes into the lottery pot being drawn. No money is created or destroyed.
INCOME_TAX_BRACKETS = (  # (top of the bracket, rate); None = no top. A Ⓜ1M week pays about 9.6% overall, and
    (1_000.0, 0.00),       # the overall rate climbs toward 15% above that.
    (10_000.0, 0.03),
    (100_000.0, 0.06),
    (1_000_000.0, 0.10),
    (None, 0.15),
)
INCOME_TAX_REBATE_SHARE = 0.20   # to the bottom of the leaderboard
INCOME_TAX_BOTTOM_SHARE = 0.25   # the poorest quarter of active players gets the rebate
INCOME_TAX_ACTIVE_DAYS = 14      # "active": anything on their activity log in the last two weeks


def income_tax_due(income):
    """Tax on a week's gain of `income`, bracket by bracket."""
    income, tax, low = max(0.0, float(income)), 0.0, 0.0
    for top, rate in INCOME_TAX_BRACKETS:
        if top is None or income <= top:
            return floor_cents(tax + (income - low) * rate)
        tax += (top - low) * rate
        low = top
    return floor_cents(tax)


def income_tax_rate(income):
    """The marginal rate on the next Ⓜ of a week's gain of `income`."""
    for top, rate in INCOME_TAX_BRACKETS:
        if top is None or income < top:
            return rate
    return INCOME_TAX_BRACKETS[-1][1]


def set_missing_tax_marks(db):
    """Start the clock for players we haven't seen yet (new accounts, or everyone on the first run): they're taxed only
    on what they gain from now on. Cheap when there's nobody new."""
    if db.execute("SELECT 1 FROM users WHERE tax_mark IS NULL LIMIT 1").fetchone() is None:
        return
    worth = net_worths(db)
    for r in db.execute("SELECT id FROM users WHERE tax_mark IS NULL").fetchall():
        db.execute("UPDATE users SET tax_mark = ? WHERE id = ? AND tax_mark IS NULL",
                   (cents(worth.get(r["id"], 0.0)), r["id"]))
    db.commit()


def shift_tax_mark(db, user_id, amount):
    """Money that isn't income (an admin's adjustment, a tax rebate) moves the taxed level with it."""
    db.execute("UPDATE users SET tax_mark = ROUND(tax_mark + ?, 2) WHERE id = ? AND tax_mark IS NOT NULL",
               (cents(amount), user_id))


def taxable_gain(db, user_id, worth=None):
    """(gain so far this week, tax that would be due on it) for one player."""
    row = db.execute("SELECT tax_mark FROM users WHERE id = ?", (user_id,)).fetchone()
    if row is None or row["tax_mark"] is None:
        return 0.0, 0.0
    w = net_worths(db).get(user_id, 0.0) if worth is None else worth
    gain = max(0.0, cents(w - row["tax_mark"]))
    return gain, income_tax_due(gain)


def collect_income_tax(db, draw_id):
    """Collect this week's income tax, once per lottery draw. Call outside a transaction, before the draw."""
    key = f"income_tax_draw_{draw_id}"
    db.execute("BEGIN IMMEDIATE")
    try:
        if db.execute("SELECT 1 FROM site_settings WHERE key = ?", (key,)).fetchone() is not None:
            db.execute("ROLLBACK")
            return None
        worth = _compute_net_worths(db)
        users = db.execute("SELECT id, balance, tax_mark, held, email_verified FROM users").fetchall()
        collected, payers = 0.0, set()
        for u in users:
            w = cents(worth.get(u["id"], u["balance"]))
            if u["tax_mark"] is None:
                db.execute("UPDATE users SET tax_mark = ? WHERE id = ?", (w, u["id"]))
                continue
            gain = cents(w - u["tax_mark"])
            tax = income_tax_due(gain) if gain > 0 and not u["held"] else 0.0
            if tax < 0.01:
                continue
            paid = min(tax, floor_cents(max(0.0, u["balance"])))  # can't take what's tied up in open bets
            if paid < 0.01:
                continue
            # Only the part of the gain whose tax was actually paid counts as taxed; the rest is taxed next week.
            settled = gain * paid / tax
            db.execute("UPDATE users SET balance = ROUND(balance - ?, 2), tax_mark = ROUND(tax_mark + ?, 2) "
                       "WHERE id = ?", (paid, cents(settled - paid), u["id"]))
            log_activity(db, u["id"], "tax", -paid, None,
                         f"Weekly income tax on a Ⓜ{gain:,.2f} gain (top rate {income_tax_rate(gain):.0%})"
                         + ("" if paid >= tax else f"; Ⓜ{tax - paid:,.2f} more is due once you have the cash"))
            collected = cents(collected + paid)
            payers.add(u["id"])
        rebates = 0.0
        if collected:
            since = (datetime.now() - timedelta(days=INCOME_TAX_ACTIVE_DAYS)).strftime("%Y-%m-%d %H:%M:%S")
            active = {r[0] for r in db.execute("SELECT DISTINCT user_id FROM activity WHERE created_at >= ?", (since,))}
            pool = sorted((u for u in users if u["id"] in active and u["id"] not in payers
                           and not u["held"] and u["email_verified"]),
                          key=lambda u: (worth.get(u["id"], 0.0), u["id"]))
            bottom = pool[:max(1, math.ceil(len(pool) * INCOME_TAX_BOTTOM_SHARE))] if pool else []
            if bottom:
                each = floor_cents(collected * INCOME_TAX_REBATE_SHARE / len(bottom))
                if each >= 0.01:
                    for u in bottom:
                        db.execute("UPDATE users SET balance = ROUND(balance + ?, 2) WHERE id = ?", (each, u["id"]))
                        shift_tax_mark(db, u["id"], each)
                        log_activity(db, u["id"], "tax", each, None,
                                     "Income tax rebate: your share of this week's tax, paid to the bottom of the leaderboard")
                    rebates = cents(each * len(bottom))
            add_to_lottery_pot(db, cents(collected - rebates), "tax")
        db.execute("INSERT INTO site_settings (key, value, updated_at) VALUES (?, ?, ?)",
                   (key, json.dumps({"collected": collected, "rebates": rebates, "payers": len(payers)}), now_str()))
        db.execute("COMMIT")
    except Exception:
        db.execute("ROLLBACK")
        raise
    with _net_worth_lock:
        _net_worth_cache.clear()
    return {"collected": collected, "rebates": rebates, "payers": len(payers)}


def settle_due_lottery(db, force_draw_id=None, winning_code=None):
    """Settle any open lottery draw whose Friday 2:45 PM draw time has passed. Safe to call on every request."""
    if force_draw_id is None:
        due = db.execute(
            "SELECT id FROM lottery_draws WHERE status = 'open' AND draws_at <= ? LIMIT 1",
            (now_str(),),
        ).fetchone()
        if due is None:
            return None
        target_id = due["id"]
    else:
        target_id = force_draw_id
    # tax first, so this week's tax goes into the pot being drawn
    collect_income_tax(db, target_id)

    db.execute("BEGIN IMMEDIATE")
    try:
        draw = db.execute("SELECT * FROM lottery_draws WHERE id = ? AND status = 'open'", (target_id,)).fetchone()
        if draw is None or (force_draw_id is None and draw["draws_at"] > now_str()):
            db.execute("ROLLBACK")
            return None
        w_code = winning_code if (winning_code in LOTTERY_ALL_CODES) else secrets.choice(LOTTERY_ALL_CODES)
        tickets = db.execute(
            "SELECT t.*, u.username FROM lottery_tickets t JOIN users u ON u.id = t.user_id "
            "WHERE t.draw_id = ? AND t.status = 'open' ORDER BY t.id",
            (draw["id"],),
        ).fetchall()

        pot = cents(draw["pot"])
        by_tier = {tier: [] for tier in LOTTERY_TIER_SHARES}
        losers = []
        for t in tickets:
            tier, _share = score_lottery_ticket(t["code"], w_code)
            (by_tier[tier] if tier in by_tier else losers).append(t)
        jackpot_tickets = by_tier["jackpot"]

        # Each tier's share of the pot is split equally among its tickets (rounded down to the cent). Shares nobody
        # won, and the rounding, roll over to next week. Nothing is paid beyond what's in the pot.
        jackpot_paid = other_paid = 0.0
        winner_names = []
        code_txt = lambda t: f"{format_lottery_code(t['code'])} vs {format_lottery_code(w_code)}"
        for tier, share in LOTTERY_TIER_SHARES.items():
            tix = by_tier[tier]
            if not tix:
                continue
            each = floor_cents(pot * share / len(tix))
            for t in tix:
                db.execute("UPDATE lottery_tickets SET status = 'drawn', tier = ?, payout = ? WHERE id = ?",
                           (tier, each, t["id"]))
                if each <= 0:
                    continue
                db.execute("UPDATE users SET balance = ROUND(balance + ?, 2) WHERE id = ?", (each, t["user_id"]))
                if tier == "jackpot":
                    winner_names.append(t["username"])
                    detail = f"Lottery JACKPOT! Ticket {code_txt(t)}"
                else:
                    detail = f"Lottery win ({LOTTERY_TIER_NAMES[tier]}, {share:.0%} of the pot shared by {len(tix)}): {code_txt(t)}"
                log_activity(db, t["user_id"], "lottery", each, None, detail)
            paid = cents(each * len(tix))
            if tier == "jackpot":
                jackpot_paid = paid
            else:
                other_paid = cents(other_paid + paid)
        for t in losers:
            db.execute("UPDATE lottery_tickets SET status = 'drawn', tier = 'none', payout = 0 WHERE id = ?", (t["id"],))
        next_pot = max(0.0, cents(pot - jackpot_paid - other_paid))

        now = now_str()
        w_label = ", ".join(winner_names)
        db.execute(
            "UPDATE lottery_draws SET status = 'drawn', winning_code = ?, jackpot_paid = ?, other_paid = ?, "
            "winner_name = ?, drawn_at = ? WHERE id = ?",
            (w_code, jackpot_paid, other_paid, w_label, now, draw["id"]),
        )
        if jackpot_tickets:
            banner = f"🎉 {w_label} won the Ⓜ{jackpot_paid:,.2f} weekly lottery jackpot with {format_lottery_code(w_code)}!"
            set_setting(db, "lottery_banner", banner)
        else:
            set_setting(db, "lottery_banner", "")

        next_draws_at = next_lottery_draw_dt().strftime("%Y-%m-%d %H:%M:%S")
        next_mid = _insert_lottery_market(db, next_draws_at)
        db.execute(
            "INSERT INTO lottery_draws (opens_at, draws_at, status, pot, market_id) VALUES (?, ?, 'open', ?, ?)",
            (now, next_draws_at, next_pot, next_mid),
        )
        db.execute("COMMIT")
        # Auto-resolve this draw's linked Yes/No market (any leftover LMSR pot flows into next week's pot!).
        if draw["market_id"] is not None:
            lm = db.execute("SELECT status FROM markets WHERE id = ?", (draw["market_id"],)).fetchone()
            if lm is not None and lm["status"] == "open":
                outs = get_outcomes(db, draw["market_id"])
                if len(outs) >= 2:
                    win_oid = outs[0]["id"] if jackpot_tickets else outs[1]["id"]
                    try:
                        resolve_market(db, draw["market_id"], win_oid)
                    except TradeError:
                        pass
        return {"draw_id": draw["id"], "winning_code": w_code, "jackpot_paid": jackpot_paid,
                "other_paid": other_paid, "winners": winner_names, "next_pot": next_pot,
                "market_id": draw["market_id"]}
    except Exception:
        db.execute("ROLLBACK")
        raise


def adjust_lottery_pot(db, amount, reason=""):
    """Admin: add to or subtract from the active lottery draw's pot (floored at Ⓜ0)."""
    amt = cents(amount)
    if not math.isfinite(amt) or amt == 0 or abs(amt) > 1_000_000:
        raise TradeError("Enter a non-zero adjustment up to ±1,000,000.")
    db.execute("BEGIN IMMEDIATE")
    try:
        draw = ensure_open_lottery_draw(db)
        before = draw["pot"]
        after = max(0.0, cents(before + amt))
        delta = cents(after - before)
        db.execute(
            "UPDATE lottery_draws SET pot = ?, admin_adjust = ROUND(admin_adjust + ?, 2) WHERE id = ?",
            (after, delta, draw["id"]),
        )
        db.execute("COMMIT")
        return draw["id"], before, after, delta
    except Exception:
        db.execute("ROLLBACK")
        raise


def sell_lottery_ticket(db, user_id, ticket_id):
    """Player sells back one of their open lottery tickets for half what it cost (lottery_sellback), freeing its
    3-digit code back into the weekly pool and taking that out of the active pot."""
    db.execute("BEGIN IMMEDIATE")
    try:
        t = db.execute(
            "SELECT * FROM lottery_tickets WHERE id = ? AND user_id = ? AND status = 'open'",
            (ticket_id, user_id),
        ).fetchone()
        if t is None:
            raise TradeError("That open lottery ticket wasn't found.")
        draw = db.execute("SELECT * FROM lottery_draws WHERE id = ? AND status = 'open'", (t["draw_id"],)).fetchone()
        if draw is None or draw["draws_at"] <= now_str():
            raise TradeError("This week's draw is already closed.")
        payout = lottery_sellback(t["price"])
        db.execute("UPDATE lottery_tickets SET status = 'cancelled' WHERE id = ?", (ticket_id,))
        db.execute("UPDATE users SET balance = ROUND(balance + ?, 2) WHERE id = ?", (payout, user_id))
        log_activity(db, user_id, "lottery", payout, None,
                     f"Sold lottery ticket {format_lottery_code(t['code'])} for Ⓜ{payout:,.2f}")
        new_pot = max(0.0, cents(draw["pot"] - payout))
        new_sales = max(0.0, cents(draw["ticket_sales"] - payout))
        db.execute("UPDATE lottery_draws SET pot = ?, ticket_sales = ? WHERE id = ?", (new_pot, new_sales, draw["id"]))
        db.execute("COMMIT")
        return t, payout
    except Exception:
        db.execute("ROLLBACK")
        raise


def sell_lottery_tickets_bulk(db, user_id, ticket_ids=None):
    """Sell multiple (or all, when ticket_ids is None) of a player's open lottery tickets for half what each cost."""
    db.execute("BEGIN IMMEDIATE")
    try:
        draw = ensure_open_lottery_draw(db)
        if draw["draws_at"] <= now_str():
            raise TradeError("This week's draw is already closed.")
        if ticket_ids is None:
            rows = db.execute(
                "SELECT * FROM lottery_tickets WHERE draw_id = ? AND user_id = ? AND status = 'open' ORDER BY id",
                (draw["id"], user_id),
            ).fetchall()
        else:
            ids = [int(i) for i in dict.fromkeys(ticket_ids)]
            if not ids:
                raise TradeError("Select at least one open ticket to sell.")
            marks = ",".join("?" * len(ids))
            rows = db.execute(
                f"SELECT * FROM lottery_tickets WHERE draw_id = ? AND user_id = ? AND status = 'open' AND id IN ({marks}) ORDER BY id",
                [draw["id"], user_id, *ids],
            ).fetchall()
        if not rows:
            raise TradeError("No matching open lottery tickets found to sell.")
        count = len(rows)
        total_payout = cents(sum(lottery_sellback(r["price"]) for r in rows))
        marks = ",".join("?" * count)
        db.execute(f"UPDATE lottery_tickets SET status = 'cancelled' WHERE id IN ({marks})", [r["id"] for r in rows])
        db.execute("UPDATE users SET balance = ROUND(balance + ?, 2) WHERE id = ?", (total_payout, user_id))
        shown = ", ".join(format_lottery_code(r["code"]) for r in rows[:5]) + (f" (+{count - 5} more)" if count > 5 else "")
        log_activity(db, user_id, "lottery", total_payout, None,
                     f"Sold {count} lottery ticket{'s' if count != 1 else ''} for Ⓜ{total_payout:,.2f}: {shown}")
        new_pot = max(0.0, cents(draw["pot"] - total_payout))
        new_sales = max(0.0, cents(draw["ticket_sales"] - total_payout))
        db.execute("UPDATE lottery_draws SET pot = ?, ticket_sales = ? WHERE id = ?", (new_pot, new_sales, draw["id"]))
        db.execute("COMMIT")
        return rows, total_payout
    except Exception:
        db.execute("ROLLBACK")
        raise


def cancel_lottery_ticket(db, ticket_id):
    """Admin: cancel an open lottery ticket, refunding what it cost and taking that out of the pot."""
    db.execute("BEGIN IMMEDIATE")
    try:
        t = db.execute(
            "SELECT t.*, u.username FROM lottery_tickets t JOIN users u ON u.id = t.user_id WHERE t.id = ?",
            (ticket_id,),
        ).fetchone()
        if t is None or t["status"] != "open":
            raise TradeError("Only open tickets from the current draw can be cancelled.")
        draw = db.execute("SELECT * FROM lottery_draws WHERE id = ? AND status = 'open'", (t["draw_id"],)).fetchone()
        if draw is None:
            raise TradeError("That draw has already been evaluated.")
        refund = cents(t["price"])
        db.execute("UPDATE lottery_tickets SET status = 'cancelled' WHERE id = ?", (ticket_id,))
        db.execute("UPDATE users SET balance = ROUND(balance + ?, 2) WHERE id = ?", (refund, t["user_id"]))
        log_activity(db, t["user_id"], "lottery", refund, None,
                     f"Lottery ticket {format_lottery_code(t['code'])} cancelled and refunded by an admin")
        new_pot = max(0.0, cents(draw["pot"] - refund))
        new_sales = max(0.0, cents(draw["ticket_sales"] - refund))
        db.execute("UPDATE lottery_draws SET pot = ?, ticket_sales = ? WHERE id = ?", (new_pot, new_sales, draw["id"]))
        db.execute("COMMIT")
        return t
    except Exception:
        db.execute("ROLLBACK")
        raise


@app.get("/lottery")
def lottery():
    db = get_db()
    draw = ensure_open_lottery_draw(db)
    sold = db.execute(
        "SELECT COUNT(*) FROM lottery_tickets WHERE draw_id = ? AND status = 'open'",
        (draw["id"],),
    ).fetchone()[0]
    total_codes = len(LOTTERY_ALL_CODES)
    remaining = max(0, total_codes - sold)
    my_tickets = []
    my_own_cash = 0.0
    if g.user:
        my_tickets = db.execute(
            "SELECT * FROM lottery_tickets WHERE draw_id = ? AND user_id = ? AND status = 'open' ORDER BY id DESC",
            (draw["id"], g.user["id"]),
        ).fetchall()
        owed = db.execute(
            "SELECT COALESCE(SUM(owed), 0) FROM loans WHERE status = 'active' AND borrower_id = ?",
            (g.user["id"],),
        ).fetchone()[0]
        my_own_cash = max(0.0, cents(g.user["balance"] - owed))

    last_draw = db.execute(
        "SELECT * FROM lottery_draws WHERE status = 'drawn' ORDER BY id DESC LIMIT 1"
    ).fetchone()
    last_my_tickets = []
    last_winners = []
    if last_draw:
        last_winners = db.execute(
            "SELECT t.*, u.username FROM lottery_tickets t JOIN users u ON u.id = t.user_id "
            "WHERE t.draw_id = ? AND t.payout > 0 ORDER BY t.payout DESC, t.id ASC",
            (last_draw["id"],),
        ).fetchall()
        if g.user:
            last_my_tickets = db.execute(
                "SELECT * FROM lottery_tickets WHERE draw_id = ? AND user_id = ? AND status = 'drawn' "
                "ORDER BY payout DESC, id DESC",
                (last_draw["id"], g.user["id"]),
            ).fetchall()

    past_draws = db.execute(
        "SELECT * FROM lottery_draws WHERE status = 'drawn' ORDER BY id DESC LIMIT 10"
    ).fetchall()
    admin_tickets = []
    if g.user and g.user["is_admin"]:
        admin_tickets = db.execute(
            "SELECT t.*, u.username FROM lottery_tickets t JOIN users u ON u.id = t.user_id "
            "WHERE t.draw_id = ? AND t.status = 'open' ORDER BY t.id DESC",
            (draw["id"],),
        ).fetchall()

    max_buy_now = 0
    price_schedule = []
    tax_gain = tax_due = 0.0
    price_rate = lottery_price_rate(db, g.user["id"]) if g.user else 1.0
    if g.user:
        user_room = max(0, LOTTERY_MAX_PER_USER - len(my_tickets))
        schedule = lottery_price_schedule(draw["pot"], len(my_tickets), min(remaining, user_room), price_rate)
        spent = cash_room = 0
        for p in schedule:
            if spent + p > my_own_cash + EPS:
                break
            spent += p
            cash_room += 1
        max_buy_now = min(remaining, user_room, cash_room)
        price_schedule = schedule[:max_buy_now]
        tax_gain, tax_due = taxable_gain(db, g.user["id"])

    return render_template(
        "lottery.html",
        draw=draw,
        sold=sold,
        total_codes=total_codes,
        remaining=remaining,
        my_tickets=my_tickets,
        my_own_cash=my_own_cash,
        max_buy_now=max_buy_now,
        last_draw=last_draw,
        last_my_tickets=last_my_tickets,
        last_winners=last_winners,
        past_draws=past_draws,
        admin_tickets=admin_tickets,
        fmt_code=format_lottery_code,
        next_price=lottery_ticket_price(draw["pot"], len(my_tickets), price_rate),
        price_rate=price_rate,
        LOTTERY_DISCOUNT_BELOW=LOTTERY_DISCOUNT_BELOW,
        LOTTERY_DISCOUNT_RATE=LOTTERY_DISCOUNT_RATE,
        price_schedule=price_schedule,
        sellback=lottery_sellback,
        my_sellback_total=cents(sum(lottery_sellback(t["price"]) for t in my_tickets)),
        LOTTERY_BASE_PRICE=LOTTERY_BASE_PRICE,
        LOTTERY_POT_PRICE_RATE=LOTTERY_POT_PRICE_RATE,
        LOTTERY_HOLD_PRICE_RATE=LOTTERY_HOLD_PRICE_RATE,
        tax_gain=tax_gain,
        tax_due=tax_due,
        INCOME_TAX_BRACKETS=INCOME_TAX_BRACKETS,
        INCOME_TAX_REBATE_SHARE=INCOME_TAX_REBATE_SHARE,
        LOTTERY_TIER_SHARES=LOTTERY_TIER_SHARES,
        LOTTERY_TIER_NAMES=LOTTERY_TIER_NAMES,
        LOTTERY_MAX_PER_USER=LOTTERY_MAX_PER_USER,
        overdue_message=overdue_block(db, g.user["id"]) if g.user else None,
    )


@app.post("/lottery/buy")
@login_required
def lottery_buy():
    if rate_limited(("lottery-buy", g.user["id"]), 30, 60):
        flash("You're buying tickets too fast. Wait a moment and try again.", "error")
        return redirect(url_for("lottery"))
    try:
        count = int(request.form.get("count", "1"))
    except ValueError:
        flash("Enter a whole number of tickets.", "error")
        return redirect(url_for("lottery"))
    try:
        codes = buy_lottery_tickets(get_db(), g.user["id"], count)
        shown = ", ".join(format_lottery_code(c) for c in codes[:5]) + (f" (+{len(codes) - 5} more)" if len(codes) > 5 else "")
        db = get_db()
        paid = db.execute(f"SELECT COALESCE(SUM(price), 0) FROM lottery_tickets WHERE user_id = ? AND code IN "
                          f"({','.join('?' * len(codes))}) AND status = 'open'", (g.user["id"], *codes)).fetchone()[0]
        flash(f"Bought {len(codes)} lottery ticket{'s' if len(codes) != 1 else ''} for Ⓜ{paid:,.2f}: {shown}.", "success")
    except TradeError as e:
        flash(str(e), "error")
    return redirect(url_for("lottery"))


@app.post("/lottery/tickets/<int:tid>/sell")
@login_required
def lottery_sell_ticket(tid):
    try:
        t, payout = sell_lottery_ticket(get_db(), g.user["id"], tid)
        flash(f"Sold ticket {format_lottery_code(t['code'])} back for Ⓜ{payout:,.2f}.", "success")
    except TradeError as e:
        flash(str(e), "error")
    return redirect(url_for("lottery"))


@app.post("/lottery/tickets/sell-bulk")
@login_required
def lottery_sell_bulk():
    mode = request.form.get("mode", "")
    try:
        if mode == "all":
            rows, payout = sell_lottery_tickets_bulk(get_db(), g.user["id"], None)
        else:
            raw_ids = [int(x) for x in request.form.getlist("ticket_ids") if x.isdigit()]
            rows, payout = sell_lottery_tickets_bulk(get_db(), g.user["id"], raw_ids)
        flash(f"Sold {len(rows)} lottery ticket{'s' if len(rows) != 1 else ''} back for Ⓜ{payout:,.2f}.", "success")
    except TradeError as e:
        flash(str(e), "error")
    return redirect(url_for("lottery"))


# ---------------------------------------------------------------- casino
# Slots and blackjack (game rules in casino.py). Every game is one transaction: the bet comes out and any winnings go
# back in together, so a game can never be half-paid. A blackjack hand spans several requests; between them it's an
# 'open' row in casino_games and its bet counts in net worth.

def unborrowed_cash(db, user_id):
    """(cash the player can bet at the casino, 0). Borrowed money is allowed at the casino (an overdue loan still
    blocks betting, in _casino_check_bet), so that's the whole balance."""
    cash = db.execute("SELECT balance FROM users WHERE id = ?", (user_id,)).fetchone()["balance"]
    return max(0.0, cents(cash)), 0.0


def _casino_check_bet(db, user_id, bet, extra=False, allow_loans=True):
    """Validate a casino bet against the player's balance (inside the caller's transaction).
    Returns the bet in cents. `extra` is for doubling down."""
    if not isinstance(bet, (int, float)) or not math.isfinite(bet):
        raise TradeError("Enter an amount to bet.")
    bet = cents(bet)
    if bet < 0.01:  # no size limit: anything up to the player's eligible cash
        raise TradeError("Enter an amount to bet.")
    if db.execute("SELECT 1 FROM trade_bans WHERE user_id = ?", (user_id,)).fetchone():
        raise TradeError("An admin has turned off betting for your account.")
    block = overdue_block(db, user_id)
    if block:
        raise TradeError(block)
    if not allow_loans:
        avail, owed = unborrowed_cash(db, user_id)
        if avail + EPS < bet:
            if owed > 0:
                raise TradeError(
                    f"Slots can only be played with your own cash, not borrowed money. "
                    f"You have Ⓜ{avail:,.2f} available after Ⓜ{owed:,.2f} in active loans.")
            raise TradeError(f"You need Ⓜ{bet:,.2f} but have Ⓜ{avail:,.2f}.")
        return bet
    cash = db.execute("SELECT balance FROM users WHERE id = ?", (user_id,)).fetchone()["balance"]
    if cash + EPS < bet:
        raise TradeError(f"You need Ⓜ{bet:,.2f} but have Ⓜ{cash:,.2f}.")
    return bet


def _casino_house_take(db, bet, payout):
    """Track net house profit (`bet - payout`) for the current lottery draw and send only net positive
    high-water-mark profit into the weekly lottery pot, so wins offset losses and churning cannot mint pot coins."""
    delta = cents(bet - payout)
    if abs(delta) < 0.01:
        return
    draw = ensure_open_lottery_draw(db)
    prev_net = float(draw["casino_net"]) if "casino_net" in draw.keys() else 0.0
    prev_sent = float(draw["casino_inflows"]) if "casino_inflows" in draw.keys() else 0.0
    new_net = cents(prev_net + delta)
    db.execute("UPDATE lottery_draws SET casino_net = ? WHERE id = ?", (new_net, draw["id"]))
    if new_net > prev_sent + 0.005:
        add_to_lottery_pot(db, cents(new_net - prev_sent), "casino")


BIG_WIN_MIN_MULT = 10.0    # strictly greater than 10x triggers a 24h sitewide banner
BIG_WIN_MIN_PAYOUT = 10.0  # prevents 1-cent micro-bets from overwriting real big wins
BIG_WIN_HOURS = 24


def record_big_win(db, user_id, game_label, mult, payout):
    """If a casino win is strictly over 10x (and at least Ⓜ10), show a sitewide banner for 24 hours (or until replaced)."""
    if mult <= BIG_WIN_MIN_MULT + 1e-9 or payout < BIG_WIN_MIN_PAYOUT - EPS:
        return
    u = db.execute("SELECT username FROM users WHERE id = ?", (user_id,)).fetchone()
    if u is None:
        return
    mult_str = f"{mult:g}" if abs(mult - round(mult)) < 1e-6 else f"{mult:.2f}".rstrip("0").rstrip(".")
    text = f"🏆 {u['username']} hit {mult_str}× on {game_label} and won Ⓜ{payout:,.2f}!"
    expires_at = (datetime.now() + timedelta(hours=BIG_WIN_HOURS)).strftime("%Y-%m-%d %H:%M:%S")
    set_setting(db, "big_win_banner", json.dumps({"text": text, "expires_at": expires_at}))


def active_big_win_banner(db):
    raw = get_setting(db, "big_win_banner")
    if not raw:
        return ""
    try:
        data = json.loads(raw)
        if data.get("expires_at", "") > now_str():
            return data.get("text", "")
    except (ValueError, TypeError, AttributeError):
        pass
    return ""


def _casino_pay(db, user_id, amount, detail):
    """Move `amount` into (positive) or out of (negative) a player's balance and log it as casino activity."""
    if abs(amount) < 0.005:
        return
    db.execute("UPDATE users SET balance = ROUND(balance + ?, 2) WHERE id = ?", (amount, user_id))
    log_activity(db, user_id, "casino", amount, None, detail)


def play_slots(db, user_id, bet):
    """Spin the slot machine once. Returns the finished casino_games row."""
    db.execute("BEGIN IMMEDIATE")
    try:
        if not casino_enabled(db):
            raise TradeError("The casino is closed right now.")
        bet = _casino_check_bet(db, user_id, bet, allow_loans=False)
        reels = casino.spin_reels()
        mult = casino.slot_multiplier(reels)
        payout = cents(bet * mult)
        shown = " ".join(casino.slot_emoji(k) for k in reels)
        _casino_pay(db, user_id, -bet, f"Slots: bet Ⓜ{bet:,.2f}")
        if payout:
            _casino_pay(db, user_id, payout, f"Slots: {shown} paid Ⓜ{payout:,.2f} ({mult}×)")
            record_big_win(db, user_id, "Slots", mult, payout)
        _casino_house_take(db, bet, payout)
        now = now_str()
        cur = db.execute("INSERT INTO casino_games (user_id, game, bet, payout, status, result, state, created_at, "
                         "finished_at) VALUES (?, 'slots', ?, ?, 'done', ?, ?, ?, ?)",
                         (user_id, bet, payout, "win" if payout else "lose", json.dumps({"reels": reels}), now, now))
        db.execute("COMMIT")
    except Exception:
        db.execute("ROLLBACK")
        raise
    return db.execute("SELECT * FROM casino_games WHERE id = ?", (cur.lastrowid,)).fetchone()


BJ_RESULT_TEXT = {"blackjack": "Blackjack!", "win": "You win", "push": "Push", "lose": "Dealer wins"}


def _finish_blackjack(db, game, state):
    """Play out the dealer (unless the player already lost or the hand is a blackjack) and pay the result."""
    player_total = casino.hand_value(state["player"])[0]
    if player_total <= 21 and not casino.is_blackjack(state["player"]) and not casino.is_blackjack(state["dealer"]):
        casino.dealer_play(state)
    result, mult = casino.settle(state)
    payout = cents(game["bet"] * mult)
    if payout:
        _casino_pay(db, game["user_id"], payout,
                    f"Blackjack: {BJ_RESULT_TEXT[result].lower().rstrip('!')}, paid Ⓜ{payout:,.2f}")
    _casino_house_take(db, game["bet"], payout)
    db.execute("UPDATE casino_games SET status = 'done', result = ?, payout = ?, state = ?, finished_at = ? "
               "WHERE id = ?", (result, payout, json.dumps(state), now_str(), game["id"]))


def open_blackjack_hand(db, user_id):
    return db.execute("SELECT * FROM casino_games WHERE user_id = ? AND game = 'blackjack' AND status = 'open'",
                      (user_id,)).fetchone()


def start_blackjack(db, user_id, bet):
    """Deal a new blackjack hand. A blackjack for either side ends it straight away."""
    db.execute("BEGIN IMMEDIATE")
    try:
        if not casino_enabled(db):
            raise TradeError("The casino is closed right now.")
        if open_blackjack_hand(db, user_id):
            raise TradeError("Finish the hand you're playing first.")
        bet = _casino_check_bet(db, user_id, bet)
        state = casino.deal(casino.new_shoe())
        _casino_pay(db, user_id, -bet, f"Blackjack: bet Ⓜ{bet:,.2f}")
        cur = db.execute("INSERT INTO casino_games (user_id, game, bet, status, state, created_at) "
                         "VALUES (?, 'blackjack', ?, 'open', ?, ?)", (user_id, bet, json.dumps(state), now_str()))
        game = db.execute("SELECT * FROM casino_games WHERE id = ?", (cur.lastrowid,)).fetchone()
        if casino.is_blackjack(state["player"]) or casino.is_blackjack(state["dealer"]):
            _finish_blackjack(db, game, state)
        db.execute("COMMIT")
    except Exception:
        db.execute("ROLLBACK")
        raise
    return db.execute("SELECT * FROM casino_games WHERE id = ?", (cur.lastrowid,)).fetchone()


def blackjack_action(db, user_id, action):
    """hit, stand or double on the player's open hand. Works even if the casino was closed mid-hand."""
    if action not in ("hit", "stand", "double"):
        raise TradeError("Unknown move.")
    db.execute("BEGIN IMMEDIATE")
    try:
        game = open_blackjack_hand(db, user_id)
        if game is None:
            raise TradeError("You don't have a hand in play. Deal a new one.")
        state = json.loads(game["state"])
        if action == "double":
            if len(state["player"]) != 2:
                raise TradeError("You can only double down on your first two cards.")
            extra = _casino_check_bet(db, user_id, game["bet"], extra=True)
            _casino_pay(db, user_id, -extra, f"Blackjack: doubled down for another Ⓜ{extra:,.2f}")
            db.execute("UPDATE casino_games SET bet = ROUND(bet + ?, 2) WHERE id = ?", (extra, game["id"]))
            state["doubled"] = True
            state["player"].append(state["shoe"].pop())
            game = db.execute("SELECT * FROM casino_games WHERE id = ?", (game["id"],)).fetchone()
            _finish_blackjack(db, game, state)
        elif action == "hit":
            state["player"].append(state["shoe"].pop())
            if casino.hand_value(state["player"])[0] >= 21:
                _finish_blackjack(db, game, state)
            else:
                db.execute("UPDATE casino_games SET state = ? WHERE id = ?", (json.dumps(state), game["id"]))
        else:
            _finish_blackjack(db, game, state)
        db.execute("COMMIT")
    except Exception:
        db.execute("ROLLBACK")
        raise
    return db.execute("SELECT * FROM casino_games WHERE id = ?", (game["id"],)).fetchone()


def blackjack_view(game):
    """What the player may see of a hand: the dealer's second card stays hidden until the hand is over."""
    if game is None:
        return None
    state = json.loads(game["state"])
    done = game["status"] == "done"
    dealer = state["dealer"] if done else state["dealer"][:1]
    card = lambda c: {"rank": casino.card_rank(c), "suit": c[-1], "red": c[-1] in "♥♦"}
    return {
        "id": game["id"], "bet": game["bet"], "payout": game["payout"], "done": done,
        "result": game["result"], "result_text": BJ_RESULT_TEXT.get(game["result"], ""),
        "player": [card(c) for c in state["player"]], "player_total": casino.hand_value(state["player"])[0],
        "dealer": [card(c) for c in dealer], "dealer_hidden": not done,
        "dealer_total": casino.hand_value(dealer)[0], "doubled": state.get("doubled", False),
        "can_double": not done and len(state["player"]) == 2,
    }


CASINO_TOO_FAST = "You're playing too fast. Take a break and try again in a minute."


def _casino_rate_limited(quiet=False):
    if any(rate_limited(("casino", g.user["id"], window), limit, window) for limit, window in CASINO_LIMITS):
        if not quiet:
            flash(CASINO_TOO_FAST, "error")
        return True
    return False


def slots_view(row):
    """A finished spin as the page shows it: a strip of symbols per reel for the spin animation, stopping on the
    result (second to last), and the message under the machine."""
    reels = json.loads(row["state"])["reels"]
    mult = casino.slot_multiplier(reels)
    # later reels scroll past more symbols, so they stop one at a time, left to right
    strips = [casino.reel_strip(k, 32 + 11 * i) for i, k in enumerate(reels)]
    if row["payout"]:
        message = f"Won Ⓜ{row['payout']:,.2f} ({mult}× your Ⓜ{row['bet']:,.2f} bet)"
    else:
        message = f"No win. You lost Ⓜ{row['bet']:,.2f}."
    return {"strips": strips, "bet": row["bet"], "payout": row["payout"], "mult": mult, "message": message,
            "tone": "up" if row["payout"] > row["bet"] else ("" if row["payout"] else "down")}


def play_plinko(db, user_id, bet, risk="medium"):
    """Drop one Plinko ball (8 rows). Uses unborrowed cash and feeds net house profit to the lottery pot."""
    risk = risk if risk in casino.PLINKO_TABLES else "medium"
    db.execute("BEGIN IMMEDIATE")
    try:
        if not casino_enabled(db):
            raise TradeError("The casino is closed right now.")
        bet = _casino_check_bet(db, user_id, bet, allow_loans=False)
        path, bucket, mult = casino.drop_plinko(risk)
        payout = cents(bet * mult)
        _casino_pay(db, user_id, -bet, f"Plinko ({risk}): bet Ⓜ{bet:,.2f}")
        if payout:
            _casino_pay(db, user_id, payout, f"Plinko ({risk}): landed on {mult:g}×, paid Ⓜ{payout:,.2f}")
            record_big_win(db, user_id, f"Plinko ({risk})", mult, payout)
        _casino_house_take(db, bet, payout)
        now = now_str()
        result = "win" if payout >= bet else "lose"
        cur = db.execute(
            "INSERT INTO casino_games (user_id, game, bet, payout, status, result, state, created_at, finished_at) "
            "VALUES (?, 'plinko', ?, ?, 'done', ?, ?, ?, ?)",
            (user_id, bet, payout, result, json.dumps({"risk": risk, "path": path, "bucket": bucket, "mult": mult}), now, now),
        )
        db.execute("COMMIT")
    except Exception:
        db.execute("ROLLBACK")
        raise
    return db.execute("SELECT * FROM casino_games WHERE id = ?", (cur.lastrowid,)).fetchone()


def plinko_view(row):
    st = json.loads(row["state"])
    mult = st["mult"]
    if row["payout"] > row["bet"]:
        msg, tone = f"Landed on {mult:g}× — won Ⓜ{row['payout']:,.2f}!", "up"
    elif row["payout"] > 0:
        msg, tone = f"Landed on {mult:g}× — returned Ⓜ{row['payout']:,.2f}.", "muted"
    else:
        msg, tone = f"Landed on 0× — lost Ⓜ{row['bet']:,.2f}.", "down"
    return {
        "id": row["id"], "risk": st["risk"], "path": st["path"], "bucket": st["bucket"],
        "mult": mult, "bet": row["bet"], "payout": row["payout"], "message": msg, "tone": tone,
    }


def open_mines_game(db, user_id):
    return db.execute("SELECT * FROM casino_games WHERE user_id = ? AND game = 'mines' AND status = 'open'",
                      (user_id,)).fetchone()


def start_mines(db, user_id, bet, mine_count=5):
    """Start a new 5x5 Mines board. Unborrowed cash only; open game counts at its bet in net worth."""
    if not isinstance(mine_count, int) or not (1 <= mine_count < casino.MINES_TILES):
        raise TradeError("Pick between 1 and 24 mines.")
    db.execute("BEGIN IMMEDIATE")
    try:
        if not casino_enabled(db):
            raise TradeError("The casino is closed right now.")
        if open_mines_game(db, user_id):
            raise TradeError("Finish or cash out your current Mines board first.")
        bet = _casino_check_bet(db, user_id, bet, allow_loans=False)
        state = casino.new_mines_board(mine_count)
        _casino_pay(db, user_id, -bet, f"Mines ({mine_count} mines): bet Ⓜ{bet:,.2f}")
        cur = db.execute(
            "INSERT INTO casino_games (user_id, game, bet, status, state, created_at) VALUES (?, 'mines', ?, 'open', ?, ?)",
            (user_id, bet, json.dumps(state), now_str()),
        )
        db.execute("COMMIT")
    except Exception:
        db.execute("ROLLBACK")
        raise
    return db.execute("SELECT * FROM casino_games WHERE id = ?", (cur.lastrowid,)).fetchone()


def reveal_mines_tile(db, user_id, tile):
    """Reveal tile `0..24` on the player's open Mines board."""
    if not isinstance(tile, int) or not (0 <= tile < casino.MINES_TILES):
        raise TradeError("Pick a valid tile.")
    db.execute("BEGIN IMMEDIATE")
    try:
        game = open_mines_game(db, user_id)
        if game is None:
            raise TradeError("Start a Mines game first.")
        state = json.loads(game["state"])
        if tile in state["revealed"]:
            raise TradeError("That tile is already revealed.")
        now = now_str()
        if tile in state["mines"]:
            state["hit"] = tile
            _casino_house_take(db, game["bet"], 0.0)
            db.execute(
                "UPDATE casino_games SET status = 'done', result = 'lose', payout = 0, state = ?, finished_at = ? WHERE id = ?",
                (json.dumps(state), now, game["id"]),
            )
        else:
            state["revealed"].append(tile)
            safe_total = casino.MINES_TILES - state["mine_count"]
            if len(state["revealed"]) >= safe_total:
                mult = casino.mines_multiplier(state["mine_count"], len(state["revealed"]))
                payout = cents(game["bet"] * mult)
                _casino_pay(db, user_id, payout, f"Mines: cleared all {safe_total} safe tiles ({mult:.2f}×), paid Ⓜ{payout:,.2f}")
                record_big_win(db, user_id, "Mines", mult, payout)
                _casino_house_take(db, game["bet"], payout)
                db.execute(
                    "UPDATE casino_games SET status = 'done', result = 'win', payout = ?, state = ?, finished_at = ? WHERE id = ?",
                    (payout, json.dumps(state), now, game["id"]),
                )
            else:
                db.execute("UPDATE casino_games SET state = ? WHERE id = ?", (json.dumps(state), game["id"]))
        db.execute("COMMIT")
    except Exception:
        db.execute("ROLLBACK")
        raise
    return db.execute("SELECT * FROM casino_games WHERE id = ?", (game["id"],)).fetchone()


def cashout_mines(db, user_id):
    """Cash out the player's open Mines board after at least 1 safe tile."""
    db.execute("BEGIN IMMEDIATE")
    try:
        game = open_mines_game(db, user_id)
        if game is None:
            raise TradeError("No open Mines game to cash out.")
        state = json.loads(game["state"])
        n_rev = len(state["revealed"])
        if n_rev < 1:
            raise TradeError("Reveal at least one safe tile before cashing out.")
        mult = casino.mines_multiplier(state["mine_count"], n_rev)
        payout = cents(game["bet"] * mult)
        _casino_pay(db, user_id, payout, f"Mines: cashed out after {n_rev} tile{'s' if n_rev != 1 else ''} ({mult:.2f}×), paid Ⓜ{payout:,.2f}")
        record_big_win(db, user_id, "Mines", mult, payout)
        _casino_house_take(db, game["bet"], payout)
        db.execute(
            "UPDATE casino_games SET status = 'done', result = 'win', payout = ?, state = ?, finished_at = ? WHERE id = ?",
            (payout, json.dumps(state), now_str(), game["id"]),
        )
        db.execute("COMMIT")
    except Exception:
        db.execute("ROLLBACK")
        raise
    return db.execute("SELECT * FROM casino_games WHERE id = ?", (game["id"],)).fetchone()


def mines_view(game):
    """Template/JSON view of a Mines board. Never exposes mine positions while `status == 'open'`."""
    if game is None:
        return None
    st = json.loads(game["state"])
    done = game["status"] == "done"
    rev = st["revealed"]
    mc = st["mine_count"]
    mult = casino.mines_multiplier(mc, len(rev))
    next_mult = casino.mines_multiplier(mc, len(rev) + 1) if len(rev) + mc < casino.MINES_TILES else mult
    cashout_val = cents(game["bet"] * mult) if rev else 0.0
    if done:
        if game["result"] == "win":
            msg, tone = f"Cashed out Ⓜ{game['payout']:,.2f} ({mult:.2f}×)!", "up"
        else:
            msg, tone = f"Boom! Hit a mine — lost Ⓜ{game['bet']:,.2f}.", "down"
    elif rev:
        msg, tone = f"{len(rev)} safe · {mult:.2f}× (cash out Ⓜ{cashout_val:,.2f}) · next {next_mult:.2f}×", "up"
    else:
        msg, tone = f"{mc} mines hidden — click any tile (first safe tile pays {next_mult:.2f}×).", "muted"
    return {
        "id": game["id"], "bet": game["bet"], "mine_count": mc, "revealed": rev,
        "mines": st["mines"] if done else [], "hit": st.get("hit") if done else None,
        "done": done, "result": game["result"], "payout": game["payout"],
        "mult": mult, "next_mult": next_mult, "cashout_value": cashout_val,
        "can_cashout": (not done) and len(rev) >= 1,
        "message": msg, "tone": tone,
    }


def open_hilo_game(db, user_id):
    return db.execute("SELECT * FROM casino_games WHERE user_id = ? AND game = 'hilo' AND status = 'open'",
                      (user_id,)).fetchone()


def start_hilo(db, user_id, bet):
    """Start a new Hi-Lo card streak. Unborrowed cash only; open game counts at its bet in net worth."""
    db.execute("BEGIN IMMEDIATE")
    try:
        if not casino_enabled(db):
            raise TradeError("The casino is closed right now.")
        if open_hilo_game(db, user_id):
            raise TradeError("Finish or cash out your current Hi-Lo streak first.")
        bet = _casino_check_bet(db, user_id, bet, allow_loans=False)
        card = casino.draw_hilo_card()
        state = {"cards": [card], "mult": 1.0, "streak": 0}
        _casino_pay(db, user_id, -bet, f"Hi-Lo: bet Ⓜ{bet:,.2f}")
        cur = db.execute(
            "INSERT INTO casino_games (user_id, game, bet, status, state, created_at) VALUES (?, 'hilo', ?, 'open', ?, ?)",
            (user_id, bet, json.dumps(state), now_str()),
        )
        db.execute("COMMIT")
    except Exception:
        db.execute("ROLLBACK")
        raise
    return db.execute("SELECT * FROM casino_games WHERE id = ?", (cur.lastrowid,)).fetchone()


def guess_hilo(db, user_id, choice):
    """Make one Hi-Lo guess ('high', 'low', or 'same') on the player's open streak."""
    db.execute("BEGIN IMMEDIATE")
    try:
        game = open_hilo_game(db, user_id)
        if game is None:
            raise TradeError("Start a Hi-Lo game first.")
        state = json.loads(game["state"])
        cur_card = state["cards"][-1]
        opts = casino.hilo_options(cur_card)
        if choice not in opts:
            raise TradeError("Invalid choice for this card.")
        next_card = casino.draw_hilo_card()
        state["cards"].append(next_card)
        state["last_choice"] = choice
        now = now_str()
        if casino.hilo_wins(cur_card, next_card, choice):
            step_mult = opts[choice][1]
            new_mult = min(casino.HILO_MAX_MULT, int(state["mult"] * step_mult * 100.0 + 1e-9) / 100.0)
            state["mult"] = new_mult
            state["streak"] += 1
            if new_mult >= casino.HILO_MAX_MULT:
                payout = cents(game["bet"] * new_mult)
                _casino_pay(db, user_id, payout, f"Hi-Lo: maxed out at {new_mult:g}×, paid Ⓜ{payout:,.2f}")
                record_big_win(db, user_id, "Hi-Lo", new_mult, payout)
                _casino_house_take(db, game["bet"], payout)
                db.execute(
                    "UPDATE casino_games SET status = 'done', result = 'win', payout = ?, state = ?, finished_at = ? WHERE id = ?",
                    (payout, json.dumps(state), now, game["id"]),
                )
            else:
                db.execute("UPDATE casino_games SET state = ? WHERE id = ?", (json.dumps(state), game["id"]))
        else:
            _casino_house_take(db, game["bet"], 0.0)
            db.execute(
                "UPDATE casino_games SET status = 'done', result = 'lose', payout = 0, state = ?, finished_at = ? WHERE id = ?",
                (json.dumps(state), now, game["id"]),
            )
        db.execute("COMMIT")
    except Exception:
        db.execute("ROLLBACK")
        raise
    return db.execute("SELECT * FROM casino_games WHERE id = ?", (game["id"],)).fetchone()


def cashout_hilo(db, user_id):
    """Cash out an active Hi-Lo streak after at least 1 correct guess."""
    db.execute("BEGIN IMMEDIATE")
    try:
        game = open_hilo_game(db, user_id)
        if game is None:
            raise TradeError("No open Hi-Lo game to cash out.")
        state = json.loads(game["state"])
        if state["streak"] < 1:
            raise TradeError("Win at least one guess before cashing out.")
        mult = float(state["mult"])
        payout = cents(game["bet"] * mult)
        _casino_pay(db, user_id, payout, f"Hi-Lo: cashed out {state['streak']}-card streak ({mult:.2f}×), paid Ⓜ{payout:,.2f}")
        record_big_win(db, user_id, "Hi-Lo", mult, payout)
        _casino_house_take(db, game["bet"], payout)
        db.execute(
            "UPDATE casino_games SET status = 'done', result = 'win', payout = ?, state = ?, finished_at = ? WHERE id = ?",
            (payout, json.dumps(state), now_str(), game["id"]),
        )
        db.execute("COMMIT")
    except Exception:
        db.execute("ROLLBACK")
        raise
    return db.execute("SELECT * FROM casino_games WHERE id = ?", (game["id"],)).fetchone()


def hilo_view(game):
    if game is None:
        return None
    st = json.loads(game["state"])
    done = game["status"] == "done"
    cards = [{"rank": c[:-1], "suit": c[-1], "red": c[-1] in ("♥", "♦")} for c in st["cards"][-6:]]
    cur_card = st["cards"][-1]
    opts = casino.hilo_options(cur_card) if not done else {}
    mult = float(st["mult"])
    cashout_val = cents(game["bet"] * mult) if st["streak"] >= 1 else 0.0
    if done:
        if game["result"] == "win":
            msg, tone = f"Cashed out Ⓜ{game['payout']:,.2f} ({mult:.2f}× · {st['streak']} streak)!", "up"
        else:
            msg, tone = f"Wrong guess ({cur_card}) — lost Ⓜ{game['bet']:,.2f}.", "down"
    elif st["streak"] >= 1:
        msg, tone = f"{st['streak']} in a row · {mult:.2f}× (cash out Ⓜ{cashout_val:,.2f})", "up"
    else:
        msg, tone = f"Current card is {cur_card} — guess the next card!", "muted"
    return {
        "id": game["id"], "bet": game["bet"], "cards": cards, "current": cards[-1],
        "streak": st["streak"], "mult": mult, "cashout_value": cashout_val,
        "can_cashout": (not done) and st["streak"] >= 1,
        "options": [{"key": k, "label": v[0], "step_mult": v[1]} for k, v in opts.items()],
        "done": done, "result": game["result"], "payout": game["payout"],
        "message": msg, "tone": tone,
    }


def open_tower_game(db, user_id):
    return db.execute("SELECT * FROM casino_games WHERE user_id = ? AND game = 'tower' AND status = 'open'",
                      (user_id,)).fetchone()


def start_tower(db, user_id, bet, mode="easy"):
    """Start an 8-row Tower (Doors) climb. Unborrowed cash only; open game counts at its bet in net worth."""
    mode = mode if mode in casino.TOWER_MODES else "easy"
    db.execute("BEGIN IMMEDIATE")
    try:
        if not casino_enabled(db):
            raise TradeError("The casino is closed right now.")
        if open_tower_game(db, user_id):
            raise TradeError("Finish or cash out your current Tower climb first.")
        bet = _casino_check_bet(db, user_id, bet, allow_loans=False)
        state = casino.new_tower_board(mode)
        _casino_pay(db, user_id, -bet, f"Tower ({mode}): bet Ⓜ{bet:,.2f}")
        cur = db.execute(
            "INSERT INTO casino_games (user_id, game, bet, status, state, created_at) VALUES (?, 'tower', ?, 'open', ?, ?)",
            (user_id, bet, json.dumps(state), now_str()),
        )
        db.execute("COMMIT")
    except Exception:
        db.execute("ROLLBACK")
        raise
    return db.execute("SELECT * FROM casino_games WHERE id = ?", (cur.lastrowid,)).fetchone()


def pick_tower_door(db, user_id, door):
    """Pick door `0..2` on the current row of the player's open Tower climb."""
    if not isinstance(door, int) or not (0 <= door < casino.TOWER_DOORS):
        raise TradeError("Pick a valid door.")
    db.execute("BEGIN IMMEDIATE")
    try:
        game = open_tower_game(db, user_id)
        if game is None:
            raise TradeError("Start a Tower climb first.")
        state = json.loads(game["state"])
        r_idx = state["row"]
        if r_idx >= casino.TOWER_ROWS:
            raise TradeError("Tower climb is already finished.")
        now = now_str()
        state["picks"].append(door)
        if door in state["rows"][r_idx]:
            state["hit"] = [r_idx, door]
            _casino_house_take(db, game["bet"], 0.0)
            db.execute(
                "UPDATE casino_games SET status = 'done', result = 'lose', payout = 0, state = ?, finished_at = ? WHERE id = ?",
                (json.dumps(state), now, game["id"]),
            )
        else:
            state["row"] += 1
            if state["row"] >= casino.TOWER_ROWS:
                mult = casino.tower_multiplier(state["mode"], state["row"])
                payout = cents(game["bet"] * mult)
                _casino_pay(db, user_id, payout, f"Tower ({state['mode']}): reached the top ({mult:g}×), paid Ⓜ{payout:,.2f}")
                record_big_win(db, user_id, "Tower", mult, payout)
                _casino_house_take(db, game["bet"], payout)
                db.execute(
                    "UPDATE casino_games SET status = 'done', result = 'win', payout = ?, state = ?, finished_at = ? WHERE id = ?",
                    (payout, json.dumps(state), now, game["id"]),
                )
            else:
                db.execute("UPDATE casino_games SET state = ? WHERE id = ?", (json.dumps(state), game["id"]))
        db.execute("COMMIT")
    except Exception:
        db.execute("ROLLBACK")
        raise
    return db.execute("SELECT * FROM casino_games WHERE id = ?", (game["id"],)).fetchone()


def cashout_tower(db, user_id):
    """Cash out an active Tower climb after clearing at least 1 row."""
    db.execute("BEGIN IMMEDIATE")
    try:
        game = open_tower_game(db, user_id)
        if game is None:
            raise TradeError("No open Tower climb to cash out.")
        state = json.loads(game["state"])
        cleared = state["row"]
        if cleared < 1:
            raise TradeError("Clear at least one row before cashing out.")
        mult = casino.tower_multiplier(state["mode"], cleared)
        payout = cents(game["bet"] * mult)
        _casino_pay(db, user_id, payout, f"Tower ({state['mode']}): cashed out at row {cleared} ({mult:g}×), paid Ⓜ{payout:,.2f}")
        record_big_win(db, user_id, "Tower", mult, payout)
        _casino_house_take(db, game["bet"], payout)
        db.execute(
            "UPDATE casino_games SET status = 'done', result = 'win', payout = ?, state = ?, finished_at = ? WHERE id = ?",
            (payout, json.dumps(state), now_str(), game["id"]),
        )
        db.execute("COMMIT")
    except Exception:
        db.execute("ROLLBACK")
        raise
    return db.execute("SELECT * FROM casino_games WHERE id = ?", (game["id"],)).fetchone()


def tower_view(game):
    if game is None:
        return None
    st = json.loads(game["state"])
    done = game["status"] == "done"
    cleared = st["row"]
    mode = st["mode"]
    mult = casino.tower_multiplier(mode, cleared)
    next_mult = casino.tower_multiplier(mode, cleared + 1) if cleared < casino.TOWER_ROWS else mult
    cashout_val = cents(game["bet"] * mult) if cleared >= 1 else 0.0
    if done:
        if game["result"] == "win":
            msg, tone = f"Cashed out Ⓜ{game['payout']:,.2f} ({mult:g}× · row {cleared})!", "up"
        else:
            msg, tone = f"Boom! Wrong door on row {cleared + 1} — lost Ⓜ{game['bet']:,.2f}.", "down"
    elif cleared >= 1:
        msg, tone = f"Row {cleared}/{casino.TOWER_ROWS} · {mult:g}× (cash out Ⓜ{cashout_val:,.2f}) · next {next_mult:g}×", "up"
    else:
        msg, tone = f"{mode.title()} mode — pick a safe door on row 1 ({next_mult:g}×).", "muted"
    return {
        "id": game["id"], "bet": game["bet"], "mode": mode, "row": cleared,
        "picks": st["picks"], "rows": st["rows"] if done else [], "hit": st.get("hit") if done else None,
        "done": done, "result": game["result"], "payout": game["payout"],
        "mult": mult, "next_mult": next_mult, "cashout_value": cashout_val,
        "can_cashout": (not done) and cleared >= 1,
        "message": msg, "tone": tone,
    }


def _casino_bet_from_form():
    try:
        return float(request.form.get("bet", "").replace(",", "").strip())
    except ValueError:
        raise TradeError("Enter an amount to bet.")


@app.get("/casino")
def casino_page():
    db = get_db()
    hand = last_slots = last_plinko = mines = hilo = tower = None
    recent, totals, own_cash, slots_cash = [], None, 0.0, 0.0
    last_bets = {"slots": 10.0, "blackjack": 10.0, "plinko": 10.0, "mines": 10.0, "hilo": 10.0, "tower": 10.0}
    last_plinko_risk = "medium"
    last_mines_count = 5
    last_tower_mode = "easy"
    if g.user:
        uid = g.user["id"]
        game = open_blackjack_hand(db, uid)
        shown_id = session.get("casino_hand")
        if game is None and shown_id:  # show the hand that just finished until the next deal
            game = db.execute("SELECT * FROM casino_games WHERE id = ? AND user_id = ? AND game = 'blackjack'",
                              (shown_id, uid)).fetchone()
        hand = blackjack_view(game)
        slot_id = session.pop("casino_spin", None)
        if slot_id:
            row = db.execute("SELECT * FROM casino_games WHERE id = ? AND user_id = ? AND game = 'slots'",
                             (slot_id, uid)).fetchone()
            if row:
                last_slots = slots_view(row)
        plinko_id = session.pop("casino_plinko", None)
        if plinko_id:
            row = db.execute("SELECT * FROM casino_games WHERE id = ? AND user_id = ? AND game = 'plinko'",
                             (plinko_id, uid)).fetchone()
            if row:
                last_plinko = plinko_view(row)
        m_game = open_mines_game(db, uid)
        if m_game is None and session.get("casino_mines"):
            m_game = db.execute("SELECT * FROM casino_games WHERE id = ? AND user_id = ? AND game = 'mines'",
                                (session["casino_mines"], uid)).fetchone()
        mines = mines_view(m_game)
        h_game = open_hilo_game(db, uid)
        if h_game is None and session.get("casino_hilo"):
            h_game = db.execute("SELECT * FROM casino_games WHERE id = ? AND user_id = ? AND game = 'hilo'",
                                (session["casino_hilo"], uid)).fetchone()
        hilo = hilo_view(h_game)
        t_game = open_tower_game(db, uid)
        if t_game is None and session.get("casino_tower"):
            t_game = db.execute("SELECT * FROM casino_games WHERE id = ? AND user_id = ? AND game = 'tower'",
                                (session["casino_tower"], uid)).fetchone()
        tower = tower_view(t_game)
        for game_name in ("slots", "blackjack", "plinko", "mines", "hilo", "tower"):  # each bet box starts at what was bet last time
            row = db.execute("SELECT bet, state FROM casino_games WHERE user_id = ? AND game = ? ORDER BY id DESC "
                             "LIMIT 1", (uid, game_name)).fetchone()
            if row:
                st_r = json.loads(row["state"])
                doubled = game_name == "blackjack" and st_r.get("doubled")
                last_bets[game_name] = cents(row["bet"] / 2 if doubled else row["bet"])
                if game_name == "plinko" and st_r.get("risk") in casino.PLINKO_TABLES:
                    last_plinko_risk = st_r["risk"]
                if game_name == "mines" and st_r.get("mine_count"):
                    last_mines_count = int(st_r["mine_count"])
                if game_name == "tower" and st_r.get("mode") in casino.TOWER_MODES:
                    last_tower_mode = st_r["mode"]
        recent = db.execute("SELECT * FROM casino_games WHERE user_id = ? AND status = 'done' "
                            "ORDER BY id DESC LIMIT 10", (uid,)).fetchall()
        totals = db.execute("SELECT COUNT(*) AS n, COALESCE(SUM(bet), 0) AS bet, COALESCE(SUM(payout), 0) AS paid "
                            "FROM casino_games WHERE user_id = ? AND status = 'done'", (uid,)).fetchone()
        own_cash = g.user["balance"]
        slots_cash, _ = unborrowed_cash(db, uid)
    paytable = [(casino.slot_emoji(k) * 3, v[2]) for k, v in reversed(list(casino.SLOT_SYMBOLS.items()))]
    return render_template("casino.html", hand=hand, last_slots=last_slots, last_plinko=last_plinko, mines=mines,
                           hilo=hilo, tower=tower, recent=recent, totals=totals, own_cash=own_cash, slots_cash=slots_cash,
                           last_bets=last_bets, last_plinko_risk=last_plinko_risk, last_mines_count=last_mines_count,
                           last_tower_mode=last_tower_mode, TOWER_MODES=casino.TOWER_MODES, TOWER_ROWS=casino.TOWER_ROWS,
                           TOWER_DOORS=casino.TOWER_DOORS,
                           PLINKO_TABLES=casino.PLINKO_TABLES, MINES_PRESETS=casino.MINES_PRESETS,
                           MINES_TILES=casino.MINES_TILES, paytable=paytable, two_cherries=casino.SLOT_TWO_CHERRIES,
                           cherry_emoji=casino.slot_emoji("cherry"),
                           overdue_message=overdue_block(db, g.user["id"]) if g.user else None)


@app.post("/casino/slots")
@login_required
def casino_slots():
    # The page's script spins in place (asks for JSON, no reload); without it the form posts and the page reloads.
    wants_json = request.headers.get("X-Requested-With") == "fetch"
    if _casino_rate_limited(quiet=wants_json):
        return jsonify(ok=False, error=CASINO_TOO_FAST) if wants_json else redirect(url_for("casino_page") + "#slots")
    db = get_db()
    try:
        before = g.user["balance"]
        row = play_slots(db, g.user["id"], _casino_bet_from_form())
    except TradeError as e:
        if wants_json:
            return jsonify(ok=False, error=str(e))
        flash(str(e), "error")
        return redirect(url_for("casino_page") + "#slots")
    if wants_json:
        after = db.execute("SELECT balance FROM users WHERE id = ?", (g.user["id"],)).fetchone()["balance"]
        slots_avail, _ = unborrowed_cash(db, g.user["id"])
        return jsonify(ok=True, balance_from=before, balance=after, slots_cash=slots_avail,
                       win=row["payout"] > row["bet"], **slots_view(row))
    session["casino_spin"] = row["id"]
    # the top bar keeps the old balance until the last reel stops (see SLOT_REVEAL_MS in app.js)
    session["celebrate"] = {"kind": "casino", "from": before, "delay": "slots", "win": row["payout"] > row["bet"]}
    return redirect(url_for("casino_page") + "#slots")


@app.post("/casino/plinko")
@login_required
def casino_plinko():
    wants_json = request.headers.get("X-Requested-With") == "fetch"
    if _casino_rate_limited(quiet=wants_json):
        return jsonify(ok=False, error=CASINO_TOO_FAST) if wants_json else redirect(url_for("casino_page") + "#plinko")
    db = get_db()
    risk = (request.form.get("risk") or "medium").strip().lower()
    try:
        before = g.user["balance"]
        row = play_plinko(db, g.user["id"], _casino_bet_from_form(), risk=risk)
    except TradeError as e:
        if wants_json:
            return jsonify(ok=False, error=str(e))
        flash(str(e), "error")
        return redirect(url_for("casino_page") + "#plinko")
    if wants_json:
        after = db.execute("SELECT balance FROM users WHERE id = ?", (g.user["id"],)).fetchone()["balance"]
        slots_avail, _ = unborrowed_cash(db, g.user["id"])
        return jsonify(ok=True, balance_from=before, balance=after, slots_cash=slots_avail,
                       win=row["payout"] > row["bet"], **plinko_view(row))
    session["casino_plinko"] = row["id"]
    return redirect(url_for("casino_page") + "#plinko")


@app.post("/casino/mines/start")
@login_required
def casino_mines_start():
    wants_json = request.headers.get("X-Requested-With") == "fetch"
    if _casino_rate_limited(quiet=wants_json):
        return jsonify(ok=False, error=CASINO_TOO_FAST) if wants_json else redirect(url_for("casino_page") + "#mines")
    db = get_db()
    try:
        mc = int(request.form.get("mines", "5"))
    except ValueError:
        mc = 5
    try:
        before = g.user["balance"]
        row = start_mines(db, g.user["id"], _casino_bet_from_form(), mine_count=mc)
        session["casino_mines"] = row["id"]
    except TradeError as e:
        if wants_json:
            return jsonify(ok=False, error=str(e))
        flash(str(e), "error")
        return redirect(url_for("casino_page") + "#mines")
    if wants_json:
        after = db.execute("SELECT balance FROM users WHERE id = ?", (g.user["id"],)).fetchone()["balance"]
        slots_avail, _ = unborrowed_cash(db, g.user["id"])
        return jsonify(ok=True, balance_from=before, balance=after, slots_cash=slots_avail, **mines_view(row))
    return redirect(url_for("casino_page") + "#mines")


@app.post("/casino/mines/reveal")
@login_required
def casino_mines_reveal():
    wants_json = request.headers.get("X-Requested-With") == "fetch"
    db = get_db()
    try:
        tile = int(request.form.get("tile", "-1"))
        before = g.user["balance"]
        row = reveal_mines_tile(db, g.user["id"], tile)
        session["casino_mines"] = row["id"]
    except (ValueError, TradeError) as e:
        if wants_json:
            return jsonify(ok=False, error=str(e) or "Invalid tile.")
        flash(str(e) or "Invalid tile.", "error")
        return redirect(url_for("casino_page") + "#mines")
    if wants_json:
        after = db.execute("SELECT balance FROM users WHERE id = ?", (g.user["id"],)).fetchone()["balance"]
        slots_avail, _ = unborrowed_cash(db, g.user["id"])
        return jsonify(ok=True, balance_from=before, balance=after, slots_cash=slots_avail, **mines_view(row))
    return redirect(url_for("casino_page") + "#mines")


@app.post("/casino/mines/cashout")
@login_required
def casino_mines_cashout():
    wants_json = request.headers.get("X-Requested-With") == "fetch"
    db = get_db()
    try:
        before = g.user["balance"]
        row = cashout_mines(db, g.user["id"])
        session["casino_mines"] = row["id"]
    except TradeError as e:
        if wants_json:
            return jsonify(ok=False, error=str(e))
        flash(str(e), "error")
        return redirect(url_for("casino_page") + "#mines")
    if wants_json:
        after = db.execute("SELECT balance FROM users WHERE id = ?", (g.user["id"],)).fetchone()["balance"]
        slots_avail, _ = unborrowed_cash(db, g.user["id"])
        return jsonify(ok=True, balance_from=before, balance=after, slots_cash=slots_avail, **mines_view(row))
    return redirect(url_for("casino_page") + "#mines")


@app.post("/casino/hilo/start")
@login_required
def casino_hilo_start():
    wants_json = request.headers.get("X-Requested-With") == "fetch"
    if _casino_rate_limited(quiet=wants_json):
        return jsonify(ok=False, error=CASINO_TOO_FAST) if wants_json else redirect(url_for("casino_page") + "#hilo")
    db = get_db()
    try:
        before = g.user["balance"]
        row = start_hilo(db, g.user["id"], _casino_bet_from_form())
        session["casino_hilo"] = row["id"]
    except TradeError as e:
        if wants_json:
            return jsonify(ok=False, error=str(e))
        flash(str(e), "error")
        return redirect(url_for("casino_page") + "#hilo")
    if wants_json:
        after = db.execute("SELECT balance FROM users WHERE id = ?", (g.user["id"],)).fetchone()["balance"]
        slots_avail, _ = unborrowed_cash(db, g.user["id"])
        return jsonify(ok=True, balance_from=before, balance=after, slots_cash=slots_avail, **hilo_view(row))
    return redirect(url_for("casino_page") + "#hilo")


@app.post("/casino/hilo/guess")
@login_required
def casino_hilo_guess():
    wants_json = request.headers.get("X-Requested-With") == "fetch"
    db = get_db()
    choice = (request.form.get("choice") or "").strip().lower()
    try:
        before = g.user["balance"]
        row = guess_hilo(db, g.user["id"], choice)
        session["casino_hilo"] = row["id"]
    except TradeError as e:
        if wants_json:
            return jsonify(ok=False, error=str(e))
        flash(str(e), "error")
        return redirect(url_for("casino_page") + "#hilo")
    if wants_json:
        after = db.execute("SELECT balance FROM users WHERE id = ?", (g.user["id"],)).fetchone()["balance"]
        slots_avail, _ = unborrowed_cash(db, g.user["id"])
        return jsonify(ok=True, balance_from=before, balance=after, slots_cash=slots_avail, **hilo_view(row))
    return redirect(url_for("casino_page") + "#hilo")


@app.post("/casino/hilo/cashout")
@login_required
def casino_hilo_cashout():
    wants_json = request.headers.get("X-Requested-With") == "fetch"
    db = get_db()
    try:
        before = g.user["balance"]
        row = cashout_hilo(db, g.user["id"])
        session["casino_hilo"] = row["id"]
    except TradeError as e:
        if wants_json:
            return jsonify(ok=False, error=str(e))
        flash(str(e), "error")
        return redirect(url_for("casino_page") + "#hilo")
    if wants_json:
        after = db.execute("SELECT balance FROM users WHERE id = ?", (g.user["id"],)).fetchone()["balance"]
        slots_avail, _ = unborrowed_cash(db, g.user["id"])
        return jsonify(ok=True, balance_from=before, balance=after, slots_cash=slots_avail, **hilo_view(row))
    return redirect(url_for("casino_page") + "#hilo")


@app.post("/casino/tower/start")
@login_required
def casino_tower_start():
    wants_json = request.headers.get("X-Requested-With") == "fetch"
    if _casino_rate_limited(quiet=wants_json):
        return jsonify(ok=False, error=CASINO_TOO_FAST) if wants_json else redirect(url_for("casino_page") + "#tower")
    db = get_db()
    mode = (request.form.get("mode") or "easy").strip().lower()
    try:
        before = g.user["balance"]
        row = start_tower(db, g.user["id"], _casino_bet_from_form(), mode=mode)
        session["casino_tower"] = row["id"]
    except TradeError as e:
        if wants_json:
            return jsonify(ok=False, error=str(e))
        flash(str(e), "error")
        return redirect(url_for("casino_page") + "#tower")
    if wants_json:
        after = db.execute("SELECT balance FROM users WHERE id = ?", (g.user["id"],)).fetchone()["balance"]
        slots_avail, _ = unborrowed_cash(db, g.user["id"])
        return jsonify(ok=True, balance_from=before, balance=after, slots_cash=slots_avail, **tower_view(row))
    return redirect(url_for("casino_page") + "#tower")


@app.post("/casino/tower/pick")
@login_required
def casino_tower_pick():
    wants_json = request.headers.get("X-Requested-With") == "fetch"
    db = get_db()
    try:
        door = int(request.form.get("door", "-1"))
        before = g.user["balance"]
        row = pick_tower_door(db, g.user["id"], door)
        session["casino_tower"] = row["id"]
    except (ValueError, TradeError) as e:
        if wants_json:
            return jsonify(ok=False, error=str(e) or "Invalid door.")
        flash(str(e) or "Invalid door.", "error")
        return redirect(url_for("casino_page") + "#tower")
    if wants_json:
        after = db.execute("SELECT balance FROM users WHERE id = ?", (g.user["id"],)).fetchone()["balance"]
        slots_avail, _ = unborrowed_cash(db, g.user["id"])
        return jsonify(ok=True, balance_from=before, balance=after, slots_cash=slots_avail, **tower_view(row))
    return redirect(url_for("casino_page") + "#tower")


@app.post("/casino/tower/cashout")
@login_required
def casino_tower_cashout():
    wants_json = request.headers.get("X-Requested-With") == "fetch"
    db = get_db()
    try:
        before = g.user["balance"]
        row = cashout_tower(db, g.user["id"])
        session["casino_tower"] = row["id"]
    except TradeError as e:
        if wants_json:
            return jsonify(ok=False, error=str(e))
        flash(str(e), "error")
        return redirect(url_for("casino_page") + "#tower")
    if wants_json:
        after = db.execute("SELECT balance FROM users WHERE id = ?", (g.user["id"],)).fetchone()["balance"]
        slots_avail, _ = unborrowed_cash(db, g.user["id"])
        return jsonify(ok=True, balance_from=before, balance=after, slots_cash=slots_avail, **tower_view(row))
    return redirect(url_for("casino_page") + "#tower")


@app.post("/casino/blackjack/deal")
@login_required
def casino_blackjack_deal():
    if not _casino_rate_limited():
        try:
            before = g.user["balance"]
            row = start_blackjack(get_db(), g.user["id"], _casino_bet_from_form())
            session["casino_hand"] = row["id"]
            session["celebrate"] = {"kind": "casino", "from": before, "win": row["payout"] > row["bet"]}
        except TradeError as e:
            flash(str(e), "error")
    return redirect(url_for("casino_page") + "#blackjack")


@app.post("/casino/blackjack/<action>")
@login_required
def casino_blackjack_move(action):
    try:
        before = g.user["balance"]
        row = blackjack_action(get_db(), g.user["id"], action)
        session["casino_hand"] = row["id"]
        session["celebrate"] = {"kind": "casino", "from": before,
                                "win": row["status"] == "done" and row["payout"] > row["bet"]}
    except TradeError as e:
        flash(str(e), "error")
    return redirect(url_for("casino_page") + "#blackjack")


@app.post("/admin/lottery/draw")
@admin_required
def admin_lottery_draw():
    db = get_db()
    draw = ensure_open_lottery_draw(db)
    res = settle_due_lottery(db, force_draw_id=draw["id"])
    if res is None:
        flash("No open lottery draw to evaluate.", "error")
        return redirect(url_for("lottery"))
    code_txt = format_lottery_code(res["winning_code"])
    detail = (f"Winning number {code_txt}; "
              + (f"jackpot won by {', '.join(res['winners'])} (Ⓜ{res['jackpot_paid']:,.2f})"
                 if res["winners"] else f"no jackpot winner (rolled over to Ⓜ{res['next_pot']:,.2f})")
              + f"; other prizes Ⓜ{res['other_paid']:,.2f}")
    log_audit("lottery.draw_early", "site", res["draw_id"], f"Lottery draw #{res['draw_id']}", detail)
    flash(f"Draw complete! Winning number: {code_txt}. " + (
        f"🎉 Jackpot won by {', '.join(res['winners'])} (Ⓜ{res['jackpot_paid']:,.2f})!"
        if res["winners"] else f"No jackpot winner — next week's pot starts at Ⓜ{res['next_pot']:,.2f}."
    ), "success")
    return redirect(url_for("lottery") + "#last-week")


@app.post("/admin/lottery/adjust")
@admin_required
def admin_lottery_adjust():
    try:
        amount = float(request.form.get("amount", ""))
    except ValueError:
        flash("Enter a valid adjustment amount.", "error")
        return redirect(url_for("lottery") + "#admin-lottery")
    reason = request.form.get("reason", "").strip()[:200]
    try:
        draw_id, before, after, delta = adjust_lottery_pot(get_db(), amount, reason)
        log_audit("lottery.adjust_pot", "site", draw_id, f"Lottery draw #{draw_id}",
                  f"{delta:+,.2f} (Ⓜ{before:,.2f} → Ⓜ{after:,.2f})" + (f": {reason}" if reason else ""))
        flash(f"Lottery pot adjusted by {delta:+,.2f} (now Ⓜ{after:,.2f}).", "success")
    except TradeError as e:
        flash(str(e), "error")
    return redirect(url_for("lottery") + "#admin-lottery")


@app.post("/admin/lottery/tickets/<int:tid>/cancel")
@admin_required
def admin_lottery_cancel_ticket(tid):
    try:
        t = cancel_lottery_ticket(get_db(), tid)
        log_audit("lottery.cancel_ticket", "user", t["user_id"], t["username"],
                  f"Draw #{t['draw_id']}, ticket {format_lottery_code(t['code'])}, refunded Ⓜ{t['price']:,.2f}")
        flash(f"Cancelled {t['username']}'s ticket ({format_lottery_code(t['code'])}) and refunded Ⓜ{t['price']:,.2f}.", "success")
    except TradeError as e:
        flash(str(e), "error")
    return redirect(url_for("lottery") + "#admin-lottery")


# ---------------------------------------------------------------- loans between players

def loan_owed_total(principal, rate):
    """What the borrower pays back in total: the amount plus flat interest."""
    return cents(principal * (1 + rate / 100))


def close_loan_offer(db, loan, status, detail):
    """Turn down or withdraw an offer that was never taken: the held money goes back to the lender. Call inside a
    transaction."""
    db.execute("UPDATE loans SET status = ?, closed_at = ? WHERE id = ?", (status, now_str(), loan["id"]))
    db.execute("UPDATE users SET balance = ROUND(balance + ?, 2) WHERE id = ?", (loan["principal"], loan["lender_id"]))
    log_activity(db, loan["lender_id"], "loan", loan["principal"], None, detail)


def pay_loan(db, loan, amount, automatic=False):
    """Move `amount` from the borrower to the lender. Call inside a transaction, with amount <= both the borrower's
    cash and what they owe. Marks the loan repaid once nothing is left."""
    amount = cents(amount)
    if amount <= 0:
        return 0.0
    names = {r["id"]: r["username"] for r in db.execute(
        "SELECT id, username FROM users WHERE id IN (?, ?)", (loan["lender_id"], loan["borrower_id"]))}
    left = cents(loan["owed"] - amount)
    done = left < 0.005
    db.execute("UPDATE loans SET owed = ?, repaid = ROUND(repaid + ?, 2), status = ?, closed_at = ? WHERE id = ?",
               (0.0 if done else left, amount, "repaid" if done else "active", now_str() if done else None,
                loan["id"]))
    how = "Overdue loan collected" if automatic else "Loan repayment"
    db.execute("UPDATE users SET balance = ROUND(balance - ?, 2) WHERE id = ?", (amount, loan["borrower_id"]))
    log_activity(db, loan["borrower_id"], "loan", -amount, None,
                 f"{how} to {names.get(loan['lender_id'], '?')}" + (" (paid off)" if done else ""))
    db.execute("UPDATE users SET balance = ROUND(balance + ?, 2) WHERE id = ?", (amount, loan["lender_id"]))
    log_activity(db, loan["lender_id"], "loan", amount, None,
                 f"{how} from {names.get(loan['borrower_id'], '?')}" + (" (paid off)" if done else ""))
    return amount


def credit_loan(db, loan, amount, detail_borrower, detail_lender, market=None):
    """Knock `amount` off a loan without any cash moving (the lender took something else in payment). Call inside a
    transaction, with amount <= what's owed. Marks the loan repaid once nothing is left."""
    amount = cents(amount)
    if amount <= 0:
        return 0.0
    left = cents(loan["owed"] - amount)
    done = left < 0.005
    db.execute("UPDATE loans SET owed = ?, repaid = ROUND(repaid + ?, 2), status = ?, closed_at = ? WHERE id = ?",
               (0.0 if done else left, amount, "repaid" if done else "active", now_str() if done else None,
                loan["id"]))
    suffix = " (paid off)" if done else ""
    log_activity(db, loan["borrower_id"], "loan", 0, market, detail_borrower + suffix)
    log_activity(db, loan["lender_id"], "loan", 0, market, detail_lender + suffix)
    return amount


def collect_for_borrower(db, borrower_id):
    """Take what's owed on this borrower's overdue loans out of their cash, oldest first, as much as they have.
    Call inside a transaction."""
    taken = 0.0
    for loan in db.execute("SELECT * FROM loans WHERE status = 'active' AND borrower_id = ? AND due_at <= ? "
                           "ORDER BY due_at, id", (borrower_id, now_str())).fetchall():
        cash = db.execute("SELECT balance FROM users WHERE id = ?", (borrower_id,)).fetchone()["balance"]
        taken += pay_loan(db, loan, min(cash, loan["owed"]), automatic=True)
    return taken


def collect_overdue_loans(db):
    """Take what's owed on overdue loans out of the borrower's cash, as much as they have. Runs on every request,
    so money a borrower gets later (sales, payouts, bonuses) goes to their lenders until the debt is cleared.
    Oldest loans are paid first. Loan offers an overdue borrower still has open are withdrawn first, so the money
    they hold goes to their lenders as well. Before that, overdue loans get their late fees: LOAN_LATE_FEE of what's
    still owed when the due date passes, then again at the start of each further day it's unpaid, each fee on the
    new total (so they compound), until the grace period ends and lenders may collect from bets."""
    if not db.execute(f"SELECT 1 FROM loans WHERE {LATE_FEE_DUE_SQL} LIMIT 1", (LOAN_GRACE_DAYS, now_str())).fetchone() and not db.execute("SELECT 1 FROM loans l JOIN users u ON u.id = l.borrower_id WHERE l.status = 'active' "
                      "AND l.due_at <= ? AND u.balance >= 0.01 LIMIT 1", (now_str(),)).fetchone() \
            and not db.execute("SELECT 1 FROM loans o WHERE o.status = 'offered' AND EXISTS (SELECT 1 FROM loans a "
                               "WHERE a.status = 'active' AND a.borrower_id = o.lender_id AND a.due_at <= ?) LIMIT 1",
                               (now_str(),)).fetchone():
        return
    paid_borrowers = []
    db.execute("BEGIN IMMEDIATE")
    try:
        for l in db.execute(f"SELECT * FROM loans WHERE {LATE_FEE_DUE_SQL}", (LOAN_GRACE_DAYS, now_str())).fetchall():
            add_late_fees(db, l)
        for offer in db.execute("SELECT * FROM loans o WHERE o.status = 'offered' AND EXISTS (SELECT 1 FROM loans a "
                                "WHERE a.status = 'active' AND a.borrower_id = o.lender_id AND a.due_at <= ?)",
                                (now_str(),)).fetchall():
            close_loan_offer(db, offer, "cancelled", "Loan offer withdrawn: you have an overdue loan")
        for row in db.execute("SELECT DISTINCT borrower_id FROM loans WHERE status = 'active' AND due_at <= ?",
                              (now_str(),)).fetchall():
            if collect_for_borrower(db, row["borrower_id"]) > 0:
                paid_borrowers.append(row["borrower_id"])
        db.execute("COMMIT")
    except Exception:
        db.execute("ROLLBACK")
        raise
    if paid_borrowers:  # only when money actually moved, so a borrower with nothing to take isn't re-scored every request
        rescore_credit(db, *paid_borrowers, reason="overdue loan collected")


# Active loans owed another late fee: the next one is due `late_fees` days after the due date, up to LOAN_GRACE_DAYS.
LATE_FEE_DUE_SQL = ("status = 'active' AND late_fees < ? "
                    "AND datetime(due_at, '+' || late_fees || ' days') <= ?")


def late_fees_due(loan, now=None):
    """How many late fees this loan should have had by now: one at the due date and one at the start of each further
    day it's unpaid, at most LOAN_GRACE_DAYS."""
    late = (now or datetime.now()) - parse_dt(loan["due_at"])
    if late < timedelta(0):
        return 0
    return min(LOAN_GRACE_DAYS, late.days + 1)


def add_late_fees(db, loan):
    """Add every late fee this loan is owed and hasn't had (more than one if nobody visited the site for a while).
    Each is LOAN_LATE_FEE of what's owed after the fees before it. Call inside a transaction."""
    owed, penalty, done = loan["owed"], loan["penalty"], loan["late_fees"]
    due = late_fees_due(loan)
    for k in range(done, due):
        fee = cents(owed * LOAN_LATE_FEE)
        owed, penalty = cents(owed + fee), cents(penalty + fee)
        if fee > 0:
            log_activity(db, loan["borrower_id"], "loan", 0, None,
                         f"Late fee of Ⓜ{fee:,.2f} added to an overdue loan ({LOAN_LATE_FEE:.0%} of what was owed, "
                         f"day {k + 1} of {LOAN_GRACE_DAYS})")
    if due > done:
        db.execute("UPDATE loans SET late_at = COALESCE(late_at, ?), penalty = ?, owed = ?, late_fees = ? WHERE id = ?",
                   (now_str(), penalty, owed, due, loan["id"]))


def has_overdue_loan(db, user_id):
    return db.execute("SELECT 1 FROM loans WHERE status = 'active' AND borrower_id = ? AND due_at <= ?",
                      (user_id, now_str())).fetchone() is not None


def overdue_block(db, user_id):
    """Why this user can't bet, create markets or lend right now (they have an overdue loan), or None."""
    if has_overdue_loan(db, user_id):
        return ("You have an overdue loan. Buying, lending and creating markets are paused until it's paid back; "
                "selling and repaying still work.")
    return None


def loan_grace_end(db, loan):
    """When the lender may start collecting from the borrower's bets: LOAN_GRACE_DAYS after the due date, or after
    the day these rules began if the loan was already overdue then."""
    start = get_setting(db, "loans_v2_at") or "1970-01-01 00:00:00"
    base = max(loan["due_at"], start)
    return (parse_dt(base) + timedelta(days=LOAN_GRACE_DAYS)).strftime("%Y-%m-%d %H:%M:%S")


def in_default(db, loan):
    return loan["status"] == "active" and loan_grace_end(db, loan) <= now_str()


def borrower_record(db, user_id):
    """How a player has handled loans so far: {'ontime', 'late', 'default'} counts."""
    rec = {"ontime": 0, "late": 0, "default": 0}
    for l in db.execute("SELECT * FROM loans WHERE borrower_id = ? AND accepted_at IS NOT NULL "
                        "AND status IN ('repaid', 'active')", (user_id,)).fetchall():
        if l["status"] == "repaid":
            rec["ontime" if l["closed_at"] <= l["due_at"] else "late"] += 1
        elif in_default(db, l):
            rec["default"] += 1
        elif l["due_at"] <= now_str():
            rec["late"] += 1
    return rec


# ---------------------------------------------------------------- credit scores (see credit.py)

CREDIT_TTL = 3600          # a stored score older than this is recomputed when someone looks at it
CREDIT_HISTORY_GAP = 3600  # at most one history point an hour per player, unless the tier changed


def credit_config(db):
    """The scoring settings: credit.DEFAULTS, the admin's saved overrides, and the loan rules from this file."""
    cfg = credit.merged_config(get_setting(db, "credit_cfg"))
    cfg["grace_days"], cfg["limit_floor"], cfg["limit_ratio"] = LOAN_GRACE_DAYS, LOAN_CREDIT_FLOOR, LOAN_CREDIT_RATIO
    cfg["risk_floor"] = security.FLAG_THRESHOLD
    return cfg


def decode_credit(row):
    """A user_credit row as a dict with its JSON columns unpacked (None if there is no row)."""
    if row is None:
        return None
    d = dict(row)
    for key in ("factors", "reasons", "caps"):
        try:
            d[key] = json.loads(d.get(key) or "[]")
        except ValueError:
            d[key] = []
    return d


def credit_compute(db, uid, cfg, books, adjust=0):
    """credit.compute_credit with this site's inputs: the sell-now value of the player's bets and their alt-risk row."""
    rk = db.execute("SELECT score, status, links FROM user_risk WHERE user_id = ?", (uid,)).fetchone()
    risk = None
    if rk:
        try:
            links = json.loads(rk["links"] or "{}")
        except ValueError:
            links = {}
        risk = {"score": rk["score"], "status": rk["status"], "links": links}
    return credit.compute_credit(db, uid, cfg, bets=sum(books.get(uid, {}).values()), risk=risk, adjust=adjust,
                                 grace_start=get_setting(db, "loans_v2_at"))


def apply_credit(db, uid, reason="", cfg=None, books=None):
    """Score a player and store the result (plus a history point when it moved). Admin overrides are kept. Admins and
    the owner aren't scored. Don't call inside a transaction you might roll back. Returns the stored row as a dict."""
    u = db.execute("SELECT id, username, is_admin FROM users WHERE id = ?", (uid,)).fetchone()
    if u is None:
        return None
    if u["is_admin"] or uid == owner_id(db):
        db.execute("DELETE FROM user_credit WHERE user_id = ?", (uid,))
        return None
    cfg = cfg or credit_config(db)
    books = open_book_values(db) if books is None else books
    cur = db.execute("SELECT * FROM user_credit WHERE user_id = ?", (uid,)).fetchone()
    r = credit_compute(db, uid, cfg, books, cur["adjust"] if cur else 0)
    use = r["owe"] / r["base"] if r["base"] else 0.0
    now = now_str()
    db.execute(
        "INSERT INTO user_credit (user_id, score, tier, multiplier, factors, reasons, caps, thin, utilisation, "
        "ontime, late, defaulted, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(user_id) DO UPDATE SET score = excluded.score, tier = excluded.tier, "
        "multiplier = excluded.multiplier, factors = excluded.factors, reasons = excluded.reasons, "
        "caps = excluded.caps, thin = excluded.thin, utilisation = excluded.utilisation, ontime = excluded.ontime, "
        "late = excluded.late, defaulted = excluded.defaulted, updated_at = excluded.updated_at",
        (uid, r["score"], r["tier"], r["multiplier"], json.dumps(r["factors"]), json.dumps(r["reasons"]),
         json.dumps(r["caps"]), int(r["thin"]), round(use, 4), r["record"]["ontime"], r["record"]["late"],
         r["record"]["default"], now))
    last = db.execute("SELECT score, tier, created_at FROM credit_history WHERE user_id = ? ORDER BY id DESC LIMIT 1",
                      (uid,)).fetchone()
    tier_changed = last is not None and last["tier"] != r["tier"]
    if last is None or (last["score"] != r["score"] and (
            tier_changed or (datetime.now() - parse_dt(last["created_at"])).total_seconds() >= CREDIT_HISTORY_GAP)):
        db.execute("INSERT INTO credit_history (user_id, score, tier, reason, created_at) VALUES (?, ?, ?, ?, ?)",
                   (uid, r["score"], r["tier"], reason, now))
    if tier_changed:
        log_event("credit_tier_change", user_id=uid, username=u["username"],
                  detail=f"{last['tier']} → {r['tier']} ({last['score']} → {r['score']})")
    return decode_credit(db.execute("SELECT * FROM user_credit WHERE user_id = ?", (uid,)).fetchone())


def get_credit(db, uid, max_age=CREDIT_TTL, cfg=None, books=None):
    """The stored credit row (a dict), recomputed first if it is missing or older than max_age seconds. None for
    admins, the owner and unknown users."""
    row = db.execute("SELECT * FROM user_credit WHERE user_id = ?", (uid,)).fetchone()
    if row is not None:
        try:
            if (datetime.now() - parse_dt(row["updated_at"])).total_seconds() <= max_age:
                return decode_credit(row)
        except ValueError:
            pass
    return apply_credit(db, uid, "refresh", cfg, books)


def rescore_credit(db, *uids, reason=""):
    """Re-score players after something that changes their record (a loan, a repayment, an admin action). A problem
    here is logged and ignored: it must never get in the way of a loan."""
    try:
        uids = {u for u in uids if u}
        if uids:
            cfg, books = credit_config(db), open_book_values(db)
            for uid in uids:
                apply_credit(db, uid, reason, cfg, books)
    except Exception:
        app.logger.exception("credit re-score failed")


def refresh_credit(db, limit=300):
    """Bring stored scores up to date before a page filters or counts on them: score players who have none, and
    re-score borrowers whose loan became overdue, or went into default, after their score was last computed. (Those
    moments don't trigger anything on their own when the borrower has no cash to collect.)"""
    n = score_missing(db, limit)
    grace = f"+{LOAN_GRACE_DAYS} days"
    ids = [r["borrower_id"] for r in db.execute(
        "SELECT DISTINCT l.borrower_id FROM loans l JOIN user_credit c ON c.user_id = l.borrower_id "
        "WHERE l.status = 'active' AND ((l.due_at <= ? AND c.updated_at < l.due_at) "
        "OR (datetime(l.due_at, ?) <= ? AND c.updated_at < datetime(l.due_at, ?))) LIMIT ?",
        (now_str(), grace, now_str(), grace, limit))]
    if ids:
        rescore_credit(db, *ids, reason="loan overdue")
    return n + len(ids)


def score_missing(db, limit=300):
    """Score players who have no stored score yet (new accounts, or a database from before credit scores)."""
    ids = [r["id"] for r in db.execute(
        "SELECT u.id FROM users u LEFT JOIN user_credit c ON c.user_id = u.id WHERE c.user_id IS NULL "
        "AND u.is_admin = 0 AND u.id != ? ORDER BY u.id LIMIT ?", (owner_id(db) or 0, limit))]
    if ids:
        rescore_credit(db, *ids, reason="first score")
    return len(ids)


def credit_limit_detail(db, user_id, credit_row=None, books=None):
    """How much this player may owe in total, and how that comes about: the floor, or LOAN_CREDIT_RATIO times (cash +
    the sell-now value of bets - debts), whichever is more, times a multiplier from their credit score, unless an
    admin fixed their limit. Money they're owed doesn't count, so lending to an alt can't raise it."""
    cfg = credit_config(db)
    cash = db.execute("SELECT balance FROM users WHERE id = ?", (user_id,)).fetchone()["balance"]
    books = open_book_values(db) if books is None else books
    owe = db.execute("SELECT COALESCE(SUM(owed), 0) FROM loans WHERE status = 'active' AND borrower_id = ?",
                     (user_id,)).fetchone()[0]
    base = credit.base_limit(cash, sum(books.get(user_id, {}).values()), owe, cfg)
    c = credit_row if credit_row is not None else get_credit(db, user_id, cfg=cfg, books=books)
    mult = c["multiplier"] if c else 1.0
    override = c["limit_override"] if c else None
    scaled = credit.scaled_limit(cash, sum(books.get(user_id, {}).values()), owe, mult, cfg)
    return {"limit": override if override is not None else scaled, "score_limit": scaled, "owe": owe, "base": base,
            "multiplier": mult, "score": c["score"] if c else None, "tier": c["tier"] if c else None,
            "override": override, "frozen": bool(c and c["frozen"])}


def credit_limit(db, user_id, credit_row=None, books=None):
    """(limit, owed): how much this player may owe in total, and what they owe now. See credit_limit_detail."""
    d = credit_limit_detail(db, user_id, credit_row, books)
    return d["limit"], d["owe"]


def offer_loan(db, lender_id, borrower_name, principal, rate, days, note="", min_score=None):
    """Hold the lender's money and post the offer. borrower_name '' means anyone can take it. Returns the loan id;
    raises TradeError with a user-facing message."""
    principal, rate = cents(principal), round(rate, 2)
    if not (principal >= LOAN_MIN):
        raise TradeError(f"Lend at least Ⓜ{LOAN_MIN:.0f}.")
    if not (0 <= rate <= LOAN_MAX_RATE):
        raise TradeError(f"The interest rate must be between 0% and {LOAN_MAX_RATE:.0f}%.")
    if not (1 <= days <= LOAN_MAX_DAYS):
        raise TradeError(f"A loan can last from 1 to {LOAN_MAX_DAYS} days.")
    if len(note) > 120:
        raise TradeError("Keep the note under 120 characters.")
    if min_score is not None and not (credit.MIN_SCORE <= min_score <= credit.MAX_SCORE):
        raise TradeError(f"A minimum credit score must be between {credit.MIN_SCORE} and {credit.MAX_SCORE}.")
    min_score = min_score or None
    db.execute("BEGIN IMMEDIATE")
    try:
        if db.execute("SELECT 1 FROM loans WHERE status = 'active' AND borrower_id = ? LIMIT 1",
                      (lender_id,)).fetchone():
            # otherwise borrowed money could be passed on to another account, out of reach of the lender
            raise TradeError("Pay off what you've borrowed before lending.")
        borrower_id = None
        if borrower_name:
            row = db.execute("SELECT id FROM users WHERE username = ?", (borrower_name,)).fetchone()
            if row is None:
                raise TradeError(f"There's no player called “{borrower_name}”.")
            if row["id"] == lender_id:
                raise TradeError("You can't lend money to yourself.")
            borrower_id = row["id"]
        cash = db.execute("SELECT balance FROM users WHERE id = ?", (lender_id,)).fetchone()["balance"]
        if principal > cash + EPS:
            raise TradeError(f"You only have Ⓜ{cash:,.2f}.")
        cur = db.execute("INSERT INTO loans (lender_id, borrower_id, principal, rate, days, note, created_at, "
                         "min_score) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                         (lender_id, borrower_id, principal, rate, days, note, now_str(), min_score))
        db.execute("UPDATE users SET balance = ROUND(balance - ?, 2) WHERE id = ?", (principal, lender_id))
        log_activity(db, lender_id, "loan", -principal, None,
                     f"Loan offer to {borrower_name or 'anyone'} at {rate:g}% (held until taken)"
                     + (f", needs a credit score of {min_score}" if min_score else ""))
        db.execute("COMMIT")
        return cur.lastrowid
    except Exception:
        db.execute("ROLLBACK")
        raise


def accept_loan(db, loan_id, user_id):
    # Scored before the transaction opens, so a refused borrow can't leave half of a re-score (or its event) behind.
    # Always the current score, never a stale one. Admins and the owner aren't scored (c is None): the credit rules
    # (frozen, minimum score) don't apply to them, only the ordinary limits.
    c = get_credit(db, user_id, max_age=0)
    db.execute("BEGIN IMMEDIATE")
    try:
        loan = db.execute("SELECT * FROM loans WHERE id = ?", (loan_id,)).fetchone()
        if loan is None or loan["status"] != "offered":
            raise TradeError("That offer isn't available any more.")
        if loan["lender_id"] == user_id:
            raise TradeError("You can't take your own offer.")
        if loan["borrower_id"] not in (None, user_id):
            raise TradeError("That offer was made to someone else.")
        if has_overdue_loan(db, user_id):
            raise TradeError("Pay back your overdue loan before borrowing more.")
        if db.execute("SELECT 1 FROM loans WHERE status = 'offered' AND lender_id = ? LIMIT 1", (user_id,)).fetchone():
            raise TradeError("Withdraw your loan offers before borrowing.")
        if db.execute("SELECT COUNT(*) FROM loans WHERE status = 'active' AND borrower_id = ?",
                      (user_id,)).fetchone()[0] >= LOAN_MAX_ACTIVE:
            raise TradeError(f"You can have at most {LOAN_MAX_ACTIVE} loans running at once. Pay one back first.")
        owed = loan_owed_total(loan["principal"], loan["rate"])
        if c and c["frozen"]:
            log_event("credit_blocked_borrow", user_id=user_id, detail=f"loan {loan_id}: borrowing frozen")
            raise TradeError("Borrowing is paused on your account by an admin.")
        if loan["min_score"] and c and c["score"] < loan["min_score"]:
            log_event("credit_blocked_borrow", user_id=user_id,
                      detail=f"loan {loan_id}: needs {loan['min_score']}, has {c['score']}")
            raise TradeError(f"This offer needs a credit score of {loan['min_score']}; yours is {c['score']}.")
        limit, owe = credit_limit(db, user_id, credit_row=c)
        if owe + owed > limit + EPS:
            raise TradeError(f"You can owe at most Ⓜ{limit:,.2f} in total and you already owe Ⓜ{owe:,.2f}. "
                             f"This loan would make it Ⓜ{owe + owed:,.2f}.")
        now = datetime.now()
        due = (now + timedelta(days=loan["days"])).strftime("%Y-%m-%d %H:%M:%S")
        db.execute("UPDATE loans SET status = 'active', borrower_id = ?, owed = ?, accepted_at = ?, due_at = ? "
                   "WHERE id = ?", (user_id, owed, now.strftime("%Y-%m-%d %H:%M:%S"), due, loan_id))
        lender = db.execute("SELECT username FROM users WHERE id = ?", (loan["lender_id"],)).fetchone()["username"]
        db.execute("UPDATE users SET balance = ROUND(balance + ?, 2) WHERE id = ?", (loan["principal"], user_id))
        log_activity(db, user_id, "loan", loan["principal"], None,
                     f"Borrowed from {lender} at {loan['rate']:g}%, Ⓜ{owed:,.2f} due in {loan['days']} days")
        db.execute("COMMIT")
        return owed
    except Exception:
        db.execute("ROLLBACK")
        raise


def repay_loan(db, loan_id, user_id, amount=None):
    """Pay back part (amount) or all (None) of a loan. Returns the amount paid."""
    db.execute("BEGIN IMMEDIATE")
    try:
        loan = db.execute("SELECT * FROM loans WHERE id = ?", (loan_id,)).fetchone()
        if loan is None or loan["borrower_id"] != user_id or loan["status"] != "active":
            raise TradeError("You don't have that loan to pay back.")
        amount = loan["owed"] if amount is None else min(cents(amount), loan["owed"])
        if amount < 0.01:
            raise TradeError("Enter how much to pay back.")
        cash = db.execute("SELECT balance FROM users WHERE id = ?", (user_id,)).fetchone()["balance"]
        if amount > cash + EPS:
            raise TradeError(f"You only have Ⓜ{cash:,.2f}.")
        paid = pay_loan(db, loan, amount)
        db.execute("COMMIT")
        return paid
    except Exception:
        db.execute("ROLLBACK")
        raise


def shares_to_cover(q, b, idx, held, owed, against=False):
    """The fewest shares (of `held`) whose sale pays at least `owed`, or all of them if even that isn't enough.
    Searches on the value rounded down to cents, the way a sale pays out. Returns (shares, coins)."""
    sell_fn = lmsr.sell_against_value if against else lmsr.sell_value
    def worth(n):
        return floor_cents(sell_fn(q, b, idx, n))
    if worth(held) <= owed:
        return held, worth(held)
    lo, hi = 0.0, held
    for _ in range(60):
        mid = (lo + hi) / 2
        lo, hi = (mid, hi) if worth(mid) < owed else (lo, mid)
    return hi, worth(hi)


def collectable_positions(db, loan, lender_id):
    """What a lender could collect on a loan in default: the borrower's bets in markets that are still open, with the
    shares it would take to cover what's owed and what those are worth now."""
    rows = db.execute("SELECT p.outcome_id, p.side, p.shares, o.label, o.market_id FROM positions p "
                      "JOIN outcomes o ON o.id = p.outcome_id JOIN markets m ON m.id = o.market_id "
                      "WHERE p.user_id = ? AND p.shares > 0 AND m.status = 'open'", (loan["borrower_id"],)).fetchall()
    out = []
    for r in rows:
        m = db.execute("SELECT * FROM markets WHERE id = ?", (r["market_id"],)).fetchone()
        if market_state(m) != "open":
            continue
        outs = get_outcomes(db, m["id"])
        idx = [o["id"] for o in outs].index(r["outcome_id"])
        pside = r["side"] or "for"
        n, coins = shares_to_cover(
            [o["shares"] for o in outs], m["b"], idx, r["shares"], loan["owed"], against=(pside == "against"))
        if coins < 0.01:
            continue
        can_take = (trade_block_reason(db, lender_id, m["id"]) is None and late_multiplier(m) == 0
                    and overdue_block(db, lender_id) is None)
        out.append({"outcome_id": r["outcome_id"], "side": pside, "market_id": m["id"], "question": m["question"],
                    "label": side_label(r["label"], pside), "held": r["shares"], "shares": n, "value": coins, "can_take": can_take})
    return out


def seize_position(db, loan_id, lender_id, outcome_id, mode, side="for"):
    """A lender collects on a loan in default from one of the borrower's bets in an open market, only up to what is
    owed. mode 'sell' sells the shares on the borrower's behalf and pays the lender the proceeds; mode 'take' hands
    the shares to the lender at their sell-now value, which comes off the debt. Returns a message for the lender."""
    if mode not in ("sell", "take"):
        raise TradeError("Choose force sell or take over.")
    if side not in VALID_SIDES:
        raise TradeError("Unknown side.")
    db.execute("BEGIN IMMEDIATE")
    try:
        loan = db.execute("SELECT * FROM loans WHERE id = ?", (loan_id,)).fetchone()
        if loan is None or loan["lender_id"] != lender_id or loan["status"] != "active":
            raise TradeError("That isn't one of your running loans.")
        if loan_grace_end(db, loan) > now_str():
            raise TradeError(f"You can collect from their bets after {loan_grace_end(db, loan)}.")
        borrower_id = loan["borrower_id"]
        collect_for_borrower(db, borrower_id)  # cash first, the oldest loans first
        loan = db.execute("SELECT * FROM loans WHERE id = ?", (loan_id,)).fetchone()
        if loan["status"] != "active":
            db.execute("COMMIT")
            return "Their cash already covered the loan, so nothing was taken from their bets."
        o = db.execute("SELECT * FROM outcomes WHERE id = ?", (outcome_id,)).fetchone()
        m = db.execute("SELECT * FROM markets WHERE id = ?", (o["market_id"],)).fetchone() if o else None
        if m is None or market_state(m) != "open":
            raise TradeError("You can only collect from bets in markets that are still open. "
                             "Anything in a closed market is paid to lenders when it resolves.")
        pos = db.execute("SELECT * FROM positions WHERE user_id = ? AND outcome_id = ? AND side = ?",
                         (borrower_id, outcome_id, side)).fetchone()
        if pos is None or pos["shares"] <= EPS:
            raise TradeError("They don't hold that bet any more.")
        outs = get_outcomes(db, m["id"])
        idx = [x["id"] for x in outs].index(outcome_id)
        q = [x["shares"] for x in outs]
        n, coins = shares_to_cover(q, m["b"], idx, pos["shares"], loan["owed"], against=(side == "against"))
        # whole hundredths of a share (rounded up, so the sale still covers what's owed), priced like any sale
        held_centi = lmsr.to_centi_shares(pos["shares"])
        n_centi = min(held_centi, max(1, math.ceil(n * lmsr.SHARES_SCALE - 1e-9)))
        n = lmsr.from_centi_shares(n_centi)
        quote_fn = lmsr.quote_sell_against_cents if side == "against" else lmsr.quote_sell_cents
        coins = lmsr.from_cents(quote_fn([lmsr.to_centi_shares(x) for x in q], m["b"], idx, n_centi))
        if coins < 0.01:
            raise TradeError("That bet is worth less than Ⓜ0.01.")
        names = {r["id"]: r["username"] for r in db.execute(
            "SELECT id, username FROM users WHERE id IN (?, ?)", (borrower_id, lender_id))}
        label = side_label(o["label"], side)
        new_shares = lmsr.from_centi_shares(held_centi - n_centi)
        new_cost = pos["cost"] * (new_shares / pos["shares"])
        if mode == "sell":
            apply_outcome_delta(db, outs, idx, side, -n_centi)
            set_position(db, borrower_id, outcome_id, new_shares, new_cost, side=side)
            db.execute("UPDATE users SET balance = ROUND(balance + ?, 2) WHERE id = ?", (coins, borrower_id))
            log_activity(db, borrower_id, "sell", coins, m,
                         f"Forced sale of {n:,.2f} shares of “{label}” to repay {names[lender_id]}")
            db.execute("INSERT INTO trades (user_id, market_id, outcome_id, side, shares, amount, created_at) "
                       "VALUES (?, ?, ?, ?, ?, ?, ?)", (borrower_id, m["id"], outcome_id, side, -n, -coins, now_str()))
            snapshot_prices(db, m["id"], m["b"])
            process_limit_orders(db, m["id"])
            paid = pay_loan(db, loan, min(coins, loan["owed"]), automatic=True)
            msg = f"Sold {n:,.2f} shares of “{label}” for Ⓜ{coins:,.2f}. Ⓜ{paid:,.2f} went to your loan."
        else:
            block = trade_block_reason(db, lender_id, m["id"]) or overdue_block(db, lender_id)
            if block:
                raise TradeError(block)
            if late_multiplier(m) > 0:
                raise TradeError("Betting in this market is about to close, so you can only force a sale here.")
            fee = entry_fee_due(db, m, lender_id)
            if fee:
                cash = db.execute("SELECT balance FROM users WHERE id = ?", (lender_id,)).fetchone()["balance"]
                if cash + EPS < fee:
                    raise TradeError(f"Taking over a first bet in this market costs the Ⓜ{fee:,.0f} entry fee "
                                     f"and you have Ⓜ{cash:,.2f}.")
                pay_entry_fee(db, m, lender_id, names[lender_id], fee)
            mine = db.execute("SELECT * FROM positions WHERE user_id = ? AND outcome_id = ? AND side = ?",
                              (lender_id, outcome_id, side)).fetchone()
            set_position(db, borrower_id, outcome_id, new_shares, new_cost, side=side)
            set_position(db, lender_id, outcome_id, (mine["shares"] if mine else 0.0) + n,
                         (mine["cost"] if mine else 0.0) + coins, side=side)
            now = now_str()
            db.execute("INSERT INTO trades (user_id, market_id, outcome_id, side, shares, amount, created_at, via) "
                       "VALUES (?, ?, ?, ?, ?, ?, ?, 'loan')", (borrower_id, m["id"], outcome_id, side, -n, -coins, now))
            db.execute("INSERT INTO trades (user_id, market_id, outcome_id, side, shares, amount, created_at, via) "
                       "VALUES (?, ?, ?, ?, ?, ?, ?, 'loan')", (lender_id, m["id"], outcome_id, side, n, coins, now))
            credited = credit_loan(
                db, loan, min(coins, loan["owed"]),
                f"{names[lender_id]} took over {n:,.2f} shares of “{label}” (worth Ⓜ{coins:,.2f}) for your overdue loan",
                f"Took over {n:,.2f} shares of “{label}” from {names[borrower_id]} (worth Ⓜ{coins:,.2f}) "
                f"for their overdue loan", m)
            msg = f"Took over {n:,.2f} shares of “{label}” worth Ⓜ{coins:,.2f}. Ⓜ{credited:,.2f} came off the loan."
        db.execute("COMMIT")
        return msg
    except Exception:
        db.execute("ROLLBACK")
        raise


def end_loan_offer(db, loan_id, user_id, status):
    """status 'cancelled' (the lender withdraws) or 'declined' (the named borrower turns it down)."""
    db.execute("BEGIN IMMEDIATE")
    try:
        loan = db.execute("SELECT * FROM loans WHERE id = ?", (loan_id,)).fetchone()
        who = "lender_id" if status == "cancelled" else "borrower_id"
        if loan is None or loan["status"] != "offered" or loan[who] != user_id:
            raise TradeError("That offer isn't available any more.")
        if status == "cancelled":
            close_loan_offer(db, loan, status, "Loan offer withdrawn")
        else:
            name = db.execute("SELECT username FROM users WHERE id = ?", (user_id,)).fetchone()["username"]
            close_loan_offer(db, loan, status, f"Loan offer declined by {name}")
        db.execute("COMMIT")
    except Exception:
        db.execute("ROLLBACK")
        raise


LOAN_MAX_OPEN_REQUESTS = 5


def request_loan(db, borrower_id, principal, rate, days, note=""):
    """Post a borrower-initiated loan request without locking any lender's cash. Returns request id."""
    principal, rate = cents(principal), round(rate, 2)
    if not (principal >= LOAN_MIN):
        raise TradeError(f"Request at least Ⓜ{LOAN_MIN:.0f}.")
    if not (0 <= rate <= LOAN_MAX_RATE):
        raise TradeError(f"The interest rate must be between 0% and {LOAN_MAX_RATE:.0f}%.")
    if not (1 <= days <= LOAN_MAX_DAYS):
        raise TradeError(f"A loan can last from 1 to {LOAN_MAX_DAYS} days.")
    if len(note) > 120:
        raise TradeError("Keep the note under 120 characters.")
    c = get_credit(db, borrower_id, max_age=0)
    db.execute("BEGIN IMMEDIATE")
    try:
        if has_overdue_loan(db, borrower_id):
            raise TradeError("Pay back your overdue loan before requesting more.")
        if db.execute("SELECT 1 FROM loans WHERE status = 'offered' AND lender_id = ? LIMIT 1",
                      (borrower_id,)).fetchone():
            raise TradeError("Withdraw your loan offers before requesting a loan.")
        if db.execute("SELECT COUNT(*) FROM loans WHERE status = 'active' AND borrower_id = ?",
                      (borrower_id,)).fetchone()[0] >= LOAN_MAX_ACTIVE:
            raise TradeError(f"You can have at most {LOAN_MAX_ACTIVE} loans running at once. Pay one back first.")
        if db.execute("SELECT COUNT(*) FROM loan_requests WHERE status = 'open' AND borrower_id = ?",
                      (borrower_id,)).fetchone()[0] >= LOAN_MAX_OPEN_REQUESTS:
            raise TradeError(f"You can have at most {LOAN_MAX_OPEN_REQUESTS} open loan requests at once.")
        if c and c["frozen"]:
            raise TradeError("Borrowing is paused on your account by an admin.")
        owed = loan_owed_total(principal, rate)
        limit, owe = credit_limit(db, borrower_id, credit_row=c)
        if owe + owed > limit + EPS:
            raise TradeError(f"You can owe at most Ⓜ{limit:,.2f} in total and you already owe Ⓜ{owe:,.2f}. "
                             f"This request would make it Ⓜ{owe + owed:,.2f}.")
        cur = db.execute(
            "INSERT INTO loan_requests (borrower_id, principal, rate, days, note, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (borrower_id, principal, rate, days, note, now_str()),
        )
        db.execute("COMMIT")
        return cur.lastrowid
    except Exception:
        db.execute("ROLLBACK")
        raise


def fund_loan_request(db, req_id, lender_id):
    """Lender funds an open borrower request, creating an active loan immediately. Returns (loan_id, owed)."""
    req_peek = db.execute("SELECT borrower_id FROM loan_requests WHERE id = ?", (req_id,)).fetchone()
    c = get_credit(db, req_peek["borrower_id"], max_age=0) if req_peek else None
    db.execute("BEGIN IMMEDIATE")
    try:
        req = db.execute("SELECT * FROM loan_requests WHERE id = ?", (req_id,)).fetchone()
        if req is None or req["status"] != "open":
            raise TradeError("That loan request isn't open any more.")
        borrower_id = req["borrower_id"]
        if lender_id == borrower_id:
            raise TradeError("You can't fund your own loan request.")
        if db.execute("SELECT 1 FROM loans WHERE status = 'active' AND borrower_id = ? LIMIT 1",
                      (lender_id,)).fetchone():
            raise TradeError("Pay off what you've borrowed before lending.")
        cash = db.execute("SELECT balance FROM users WHERE id = ?", (lender_id,)).fetchone()["balance"]
        principal = cents(req["principal"])
        if principal > cash + EPS:
            raise TradeError(f"You only have Ⓜ{cash:,.2f}.")
        if has_overdue_loan(db, borrower_id):
            raise TradeError("That borrower currently has an overdue loan and can't borrow right now.")
        if db.execute("SELECT 1 FROM loans WHERE status = 'offered' AND lender_id = ? LIMIT 1",
                      (borrower_id,)).fetchone():
            raise TradeError("That borrower currently has open loan offers and can't borrow right now.")
        if db.execute("SELECT COUNT(*) FROM loans WHERE status = 'active' AND borrower_id = ?",
                      (borrower_id,)).fetchone()[0] >= LOAN_MAX_ACTIVE:
            raise TradeError("That borrower already has the maximum number of active loans.")
        if c and c["frozen"]:
            raise TradeError("Borrowing is paused on that player's account.")
        owed = loan_owed_total(principal, req["rate"])
        limit, owe = credit_limit(db, borrower_id, credit_row=c)
        if owe + owed > limit + EPS:
            raise TradeError("That request now exceeds the borrower's credit limit.")
        now_dt = datetime.now()
        now_s = now_dt.strftime("%Y-%m-%d %H:%M:%S")
        due_s = (now_dt + timedelta(days=req["days"])).strftime("%Y-%m-%d %H:%M:%S")
        cur = db.execute(
            "INSERT INTO loans (lender_id, borrower_id, principal, rate, days, note, status, owed, "
            "created_at, accepted_at, due_at) VALUES (?, ?, ?, ?, ?, ?, 'active', ?, ?, ?, ?)",
            (lender_id, borrower_id, principal, req["rate"], req["days"], req["note"], owed, now_s, now_s, due_s),
        )
        loan_id = cur.lastrowid
        db.execute("UPDATE loan_requests SET status = 'funded', loan_id = ?, closed_at = ? WHERE id = ?",
                   (loan_id, now_s, req_id))
        db.execute("UPDATE users SET balance = ROUND(balance - ?, 2) WHERE id = ?", (principal, lender_id))
        db.execute("UPDATE users SET balance = ROUND(balance + ?, 2) WHERE id = ?", (principal, borrower_id))
        lender_name = db.execute("SELECT username FROM users WHERE id = ?", (lender_id,)).fetchone()["username"]
        borrower_name = db.execute("SELECT username FROM users WHERE id = ?", (borrower_id,)).fetchone()["username"]
        log_activity(db, lender_id, "loan", -principal, None,
                     f"Funded loan request from {borrower_name} at {req['rate']:g}% (Ⓜ{owed:,.2f} due in {req['days']} days)")
        log_activity(db, borrower_id, "loan", principal, None,
                     f"Loan request funded by {lender_name} at {req['rate']:g}%, Ⓜ{owed:,.2f} due in {req['days']} days")
        db.execute("COMMIT")
        return loan_id, owed
    except Exception:
        db.execute("ROLLBACK")
        raise


def save_auto_lend_rule(db, user_id, enabled, min_rate=15.0, min_score=650, max_per_loan=500.0, max_days=14, max_total=1500.0):
    """Save or disable a lender's guarded Auto-Lend rule for incoming loan requests."""
    if enabled:
        min_rate = round(float(min_rate), 2)
        max_per_loan = cents(max_per_loan)
        max_total = cents(max_total)
        min_score = int(min_score)
        max_days = int(max_days)
        if not (0 <= min_rate <= LOAN_MAX_RATE):
            raise TradeError(f"Minimum interest rate must be between 0% and {LOAN_MAX_RATE:.0f}%.")
        if not (credit.MIN_SCORE <= min_score <= credit.MAX_SCORE):
            raise TradeError(f"Minimum credit score must be between {credit.MIN_SCORE} and {credit.MAX_SCORE}.")
        if not (max_per_loan >= LOAN_MIN):
            raise TradeError(f"Max per loan must be at least Ⓜ{LOAN_MIN:.0f}.")
        if not (1 <= max_days <= LOAN_MAX_DAYS):
            raise TradeError(f"Max days must be between 1 and {LOAN_MAX_DAYS}.")
        if max_total < max_per_loan - EPS:
            raise TradeError("Max total lent must be at least your max per loan.")
    db.execute(
        "INSERT INTO loan_auto_rules (user_id, enabled, min_rate, min_score, max_per_loan, max_days, max_total, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(user_id) DO UPDATE SET enabled=excluded.enabled, min_rate=excluded.min_rate, "
        "min_score=excluded.min_score, max_per_loan=excluded.max_per_loan, max_days=excluded.max_days, "
        "max_total=excluded.max_total, updated_at=excluded.updated_at",
        (user_id, 1 if enabled else 0, min_rate, min_score, max_per_loan, max_days, max_total, now_str()),
    )
    db.commit()


def try_auto_fund_loan_request(db, req_id):
    """Attempt to auto-fund a newly posted loan request using enabled lender Auto-Lend rules (lowest min_rate first).
    Returns (lender_username, loan_id, owed) if funded, else None."""
    req = db.execute("SELECT * FROM loan_requests WHERE id = ? AND status = 'open'", (req_id,)).fetchone()
    if req is None:
        return None
    borrower_id = req["borrower_id"]
    c = get_credit(db, borrower_id, max_age=0)
    b_score = c["score"] if c else None
    rules = db.execute(
        "SELECT r.*, u.username, u.balance FROM loan_auto_rules r JOIN users u ON u.id = r.user_id "
        "WHERE r.enabled = 1 AND r.user_id != ? AND r.min_rate <= ? AND r.max_days >= ? AND r.max_per_loan >= ? "
        "ORDER BY r.min_rate ASC, r.updated_at ASC",
        (borrower_id, req["rate"], req["days"], req["principal"]),
    ).fetchall()
    for rule in rules:
        if rule["min_score"] and rule["min_score"] > credit.MIN_SCORE:
            if b_score is None or b_score < rule["min_score"]:
                continue
        if float(rule["balance"]) + EPS < float(req["principal"]):
            continue
        active_lent = float(db.execute(
            "SELECT COALESCE(SUM(principal), 0) FROM loans WHERE lender_id = ? AND status = 'active'",
            (rule["user_id"],),
        ).fetchone()[0])
        if active_lent + float(req["principal"]) > float(rule["max_total"]) + EPS:
            continue
        try:
            lid, owed = fund_loan_request(db, req_id, rule["user_id"])
            rescore(db, rule["user_id"], borrower_id)
            return rule["username"], lid, owed
        except TradeError:
            continue
    return None


def cancel_loan_request(db, req_id, user_id):
    """Borrower cancels their own open loan request."""
    db.execute("BEGIN IMMEDIATE")
    try:
        req = db.execute("SELECT * FROM loan_requests WHERE id = ?", (req_id,)).fetchone()
        if req is None or req["status"] != "open" or req["borrower_id"] != user_id:
            raise TradeError("That loan request isn't open any more.")
        db.execute("UPDATE loan_requests SET status = 'cancelled', closed_at = ? WHERE id = ?", (now_str(), req_id))
        db.execute("COMMIT")
    except Exception:
        db.execute("ROLLBACK")
        raise


@app.route("/loans")
@login_required
def loans():
    db = get_db()
    uid = g.user["id"]
    q = ("SELECT l.*, lu.username AS lender, bu.username AS borrower FROM loans l "
         "JOIN users lu ON lu.id = l.lender_id LEFT JOIN users bu ON bu.id = l.borrower_id ")
    for_me = db.execute(q + "WHERE l.status = 'offered' AND l.lender_id != ? AND (l.borrower_id = ? OR l.borrower_id IS NULL) "
                        "ORDER BY l.borrower_id IS NULL, l.rate, l.id DESC", (uid, uid)).fetchall()
    borrowing = db.execute(q + "WHERE l.status = 'active' AND l.borrower_id = ? ORDER BY l.due_at", (uid,)).fetchall()
    lending = db.execute(q + "WHERE l.status IN ('offered', 'active') AND l.lender_id = ? "
                         "ORDER BY l.status = 'offered', l.due_at, l.id DESC", (uid,)).fetchall()
    history = db.execute(q + "WHERE l.status IN ('repaid', 'declined', 'cancelled', 'forgiven') "
                         "AND (l.lender_id = ? OR l.borrower_id = ?) "
                         "ORDER BY l.closed_at DESC LIMIT 30", (uid, uid)).fetchall()
    open_requests = db.execute(
        "SELECT r.*, u.username AS borrower FROM loan_requests r JOIN users u ON u.id = r.borrower_id "
        "WHERE r.status = 'open' AND r.borrower_id != ? ORDER BY r.rate DESC, r.id DESC",
        (uid,),
    ).fetchall()
    my_requests = db.execute(
        "SELECT * FROM loan_requests WHERE status = 'open' AND borrower_id = ? ORDER BY id DESC",
        (uid,),
    ).fetchall()
    auto_rule = db.execute("SELECT * FROM loan_auto_rules WHERE user_id = ?", (uid,)).fetchone()
    grace_end = {l["id"]: loan_grace_end(db, l) for l in borrowing + lending if l["status"] == "active"}
    now = now_str()
    # loans in default where this player is the lender: what they could collect from the borrower's bets
    collect = {l["id"]: collectable_positions(db, l, uid) for l in lending
               if l["status"] == "active" and grace_end[l["id"]] <= now}
    # how each borrower has handled loans before, shown beside their name (active lending + open requests)
    borrower_ids = ({l["borrower_id"] for l in lending if l["borrower_id"]}
                    | {r["borrower_id"] for r in open_requests})
    records = {bid: borrower_record(db, bid) for bid in borrower_ids}
    books = open_book_values(db)
    scores = {bid: get_credit(db, bid, books=books) for bid in records}
    mine = get_credit(db, uid, books=books)
    detail = credit_limit_detail(db, uid, credit_row=mine, books=books)
    limit, owe_now = detail["limit"], detail["owe"]
    return render_template("loans.html", for_me=for_me, borrowing=borrowing, lending=lending, history=history,
                           open_requests=open_requests, my_requests=my_requests, auto_rule=auto_rule,
                           scores=scores, my_credit=mine, limit_detail=detail, tier_options=tier_options(db),
                           prefill_to=request.args.get("to", "")[:20], grace_end=grace_end, collect=collect, records=records, credit_limit=limit,
                           overdue_message=overdue_block(db, uid), LOAN_GRACE_DAYS=LOAN_GRACE_DAYS,
                           LOAN_MAX_ACTIVE=LOAN_MAX_ACTIVE,
                           now=now_str(), owed_total=loan_owed_total, LOAN_MAX_RATE=LOAN_MAX_RATE,
                           LOAN_MAX_DAYS=LOAN_MAX_DAYS, LOAN_MIN=LOAN_MIN,
                           owe=sum(l["owed"] for l in borrowing), borrow_room=max(0.0, limit - owe_now),
                           owed_to_me=sum(l["owed"] for l in lending if l["status"] == "active"),
                           held=sum(l["principal"] for l in lending if l["status"] == "offered"))


def tier_options(db):
    """[(slug, name, floor)] for the tiers a lender can require, best first (the lowest tier means 'anyone')."""
    return [(name.lower().replace(" ", "-"), name, floor) for name, floor in credit_config(db)["tiers"]
            if floor > credit.MIN_SCORE]


def _min_score_from_form(db):
    """The minimum credit score a lender asked for: a typed number wins over the tier preset. None means anyone."""
    raw = request.form.get("min_score", "").strip()
    if raw:
        try:
            return int(raw)
        except ValueError:
            raise TradeError("The minimum credit score must be a whole number.")
    slug = request.form.get("min_tier", "")
    return next((floor for s_, _, floor in tier_options(db) if s_ == slug), None)


@app.route("/loans/all")
@throttled
def all_loans():
    """Every loan that's running right now, for anyone to see (logged in or not): who lent to whom, at what rate, what's
    still owed, the borrower's credit score, and whether it's on time, overdue or in default. Most urgent first. It only
    reads stored scores, so a public page view never triggers any scoring."""
    db = get_db()
    rows = [dict(r) for r in db.execute(
        "SELECT l.*, lu.username AS lender, bu.username AS borrower, c.score AS borrower_credit, "
        "c.tier AS borrower_tier FROM loans l JOIN users lu ON lu.id = l.lender_id "
        "JOIN users bu ON bu.id = l.borrower_id LEFT JOIN user_credit c ON c.user_id = l.borrower_id "
        "WHERE l.status = 'active' ORDER BY l.due_at, l.id")]
    now = now_str()
    for r in rows:
        r["default"] = in_default(db, r)
        r["overdue"] = r["due_at"] <= now
    rows.sort(key=lambda r: (not r["default"], not r["overdue"], r["due_at"]))
    offers = db.execute("SELECT COUNT(*) AS n, COALESCE(SUM(principal), 0) AS total FROM loans "
                        "WHERE status = 'offered'").fetchone()
    return render_template("all_loans.html", rows=rows, now=now, open_offers=offers,
                           total_owed=sum(r["owed"] for r in rows), LOAN_GRACE_DAYS=LOAN_GRACE_DAYS,
                           overdue=sum(1 for r in rows if r["overdue"] and not r["default"]),
                           defaulted=sum(1 for r in rows if r["default"]))


def _loan_number(name, kind=float):
    try:
        return kind(request.form.get(name, "").strip())
    except ValueError:
        raise TradeError("Fill in the amount, interest rate and number of days with numbers.")


@app.post("/loans/offer")
@login_required
def loan_offer():
    if rate_limited(f"loan:{g.user['id']}", 20, 3600):
        flash("You've made a lot of offers. Try again later.", "error")
        return redirect(url_for("loans"))
    try:
        borrower = request.form.get("borrower", "").strip()
        lid = offer_loan(get_db(), g.user["id"], borrower, _loan_number("amount"), _loan_number("rate"),
                         _loan_number("days", int), request.form.get("note", "").strip(),
                         _min_score_from_form(get_db()))
        loan = get_db().execute("SELECT * FROM loans WHERE id = ?", (lid,)).fetchone()
        rescore(get_db(), g.user["id"], loan["borrower_id"])
        flash(f"Offer posted: Ⓜ{loan['principal']:,.2f} to {borrower or 'anyone'} at {loan['rate']:g}%. "
              "The money is held until someone takes it; withdraw the offer any time before then.", "success")
    except TradeError as e:
        flash(str(e), "error")
    return redirect(url_for("loans"))


@app.post("/loans/<int:lid>/accept")
@login_required
def loan_accept(lid):
    try:
        owed = accept_loan(get_db(), lid, g.user["id"])
        lender = get_db().execute("SELECT lender_id FROM loans WHERE id = ?", (lid,)).fetchone()
        rescore(get_db(), g.user["id"], lender["lender_id"] if lender else None)
        rescore_credit(get_db(), g.user["id"], lender["lender_id"] if lender else None, reason="loan taken")
        flash(f"Loan taken. You owe Ⓜ{owed:,.2f}. Once it's overdue, buying, lending and creating markets are "
              "paused and anything you receive goes to the lender. If it's still unpaid "
              f"{LOAN_GRACE_DAYS} days after the due date, the lender can sell or take over your bets to cover it.",
              "success")
    except TradeError as e:
        flash(str(e), "error")
    return redirect(url_for("loans"))


@app.post("/loans/<int:lid>/repay")
@login_required
def loan_repay(lid):
    try:
        raw = request.form.get("amount", "").strip()
        amount = None if raw in ("", "all") else _loan_number("amount")
        paid = repay_loan(get_db(), lid, g.user["id"], amount)
        row = get_db().execute("SELECT lender_id FROM loans WHERE id = ?", (lid,)).fetchone()
        rescore_credit(get_db(), g.user["id"], row["lender_id"] if row else None, reason="loan repayment")
        flash(f"Paid back Ⓜ{paid:,.2f}.", "success")
    except TradeError as e:
        flash(str(e), "error")
    return redirect(url_for("loans"))


@app.post("/loans/<int:lid>/collect")
@login_required
def loan_collect(lid):
    if rate_limited(f"collect:{g.user['id']}", 30, 3600):
        flash("You've done that a lot. Try again later.", "error")
        return redirect(url_for("loans"))
    try:
        try:
            outcome_id = int(request.form.get("outcome_id", ""))
        except ValueError:
            raise TradeError("Pick a bet to collect from.")
        side = normalize_side(request.form.get("side")) or "for"
        msg = seize_position(get_db(), lid, g.user["id"], outcome_id, request.form.get("mode", ""), side=side)
        loan = get_db().execute("SELECT borrower_id FROM loans WHERE id = ?", (lid,)).fetchone()
        rescore(get_db(), g.user["id"], loan["borrower_id"] if loan else None)
        rescore_credit(get_db(), g.user["id"], loan["borrower_id"] if loan else None, reason="collected from bets")
        flash(msg, "success")
    except TradeError as e:
        flash(str(e), "error")
    return redirect(url_for("loans"))


@app.post("/loans/<int:lid>/cancel")
@login_required
def loan_cancel(lid):
    try:
        end_loan_offer(get_db(), lid, g.user["id"], "cancelled")
        flash("Offer withdrawn. The money is back in your balance.", "success")
    except TradeError as e:
        flash(str(e), "error")
    return redirect(url_for("loans"))


@app.post("/loans/<int:lid>/decline")
@login_required
def loan_decline(lid):
    try:
        end_loan_offer(get_db(), lid, g.user["id"], "declined")
        flash("Offer declined.", "success")
    except TradeError as e:
        flash(str(e), "error")
    return redirect(url_for("loans"))


@app.post("/loans/request")
@login_required
def loan_request_create():
    if rate_limited(f"loan_req:{g.user['id']}", 20, 3600):
        flash("You've posted a lot of loan requests. Try again later.", "error")
        return redirect(url_for("loans"))
    try:
        rid = request_loan(
            get_db(), g.user["id"], _loan_number("amount"), _loan_number("rate"),
            _loan_number("days", int), request.form.get("note", "").strip(),
        )
        matched = try_auto_fund_loan_request(get_db(), rid)
        if matched:
            lender_name, _, owed = matched
            flash(f"Your loan request was instantly auto-funded by {lender_name}! You'll owe Ⓜ{owed:,.2f}.", "success")
        else:
            req = get_db().execute("SELECT * FROM loan_requests WHERE id = ?", (rid,)).fetchone()
            flash(f"Loan request posted: Ⓜ{req['principal']:,.2f} at {req['rate']:g}% for {req['days']} days. "
                  "Any lender can fund it directly.", "success")
    except TradeError as e:
        flash(str(e), "error")
    return redirect(url_for("loans"))


@app.post("/loans/requests/<int:rid>/fund")
@login_required
def loan_request_fund(rid):
    try:
        db = get_db()
        req = db.execute("SELECT borrower_id FROM loan_requests WHERE id = ?", (rid,)).fetchone()
        lid, owed = fund_loan_request(db, rid, g.user["id"])
        rescore(db, g.user["id"], req["borrower_id"] if req else None)
        flash(f"Loan funded! They'll owe you Ⓜ{owed:,.2f}.", "success")
    except TradeError as e:
        flash(str(e), "error")
    return redirect(url_for("loans"))


@app.post("/loans/requests/<int:rid>/cancel")
@login_required
def loan_request_cancel(rid):
    try:
        cancel_loan_request(get_db(), rid, g.user["id"])
        flash("Loan request cancelled.", "success")
    except TradeError as e:
        flash(str(e), "error")
    return redirect(url_for("loans"))


@app.post("/loans/auto")
@login_required
def loan_auto_save():
    db = get_db()
    try:
        if request.form.get("disable") == "1":
            save_auto_lend_rule(db, g.user["id"], False)
            flash("Auto-lend turned off.", "success")
        else:
            save_auto_lend_rule(
                db, g.user["id"], True,
                min_rate=_loan_number("min_rate"),
                min_score=_loan_number("min_score", int),
                max_per_loan=_loan_number("max_per_loan"),
                max_days=_loan_number("max_days", int),
                max_total=_loan_number("max_total"),
            )
            flash("Auto-lend saved and enabled! Your cash stays free until a matching loan request is posted.", "success")
    except TradeError as e:
        flash(str(e), "error")
    return redirect(url_for("loans"))


# ---------------------------------------------------------------- routes: credit scores

def score_line_points(values, w=240, h=56):
    """SVG polyline points for a list of scores (300-850) in a w x h box, oldest first."""
    if not values:
        return ""
    if len(values) == 1:
        values = values * 2
    lo, hi = min(values), max(values)
    if hi - lo < 30:  # a nearly flat history stays nearly flat
        mid = (hi + lo) / 2
        lo, hi = mid - 15, mid + 15
    pad, n = 4, len(values) - 1
    return " ".join(f"{pad + k * (w - 2 * pad) / n:.1f},{pad + (hi - v) / (hi - lo) * (h - 2 * pad):.1f}"
                    for k, v in enumerate(values))


def credit_history_points(db, uid, days=90):
    since = (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
    rows = db.execute("SELECT score, tier, reason, created_at FROM credit_history WHERE user_id = ? AND created_at >= ? "
                      "ORDER BY id", (uid, since)).fetchall()
    return rows, score_line_points([r["score"] for r in rows])


def _credit_page(db, target, full):
    """Render a credit report for `target` (a users row). `full` shows the factor breakdown (the player themself, or
    an admin); lenders see the score, tier and loan record."""
    c = get_credit(db, target["id"], max_age=60)
    if c is None:
        abort(404)
    detail = credit_limit_detail(db, target["id"], credit_row=c)
    if not g.user["is_admin"]:
        c = credit.redact(c)  # nothing from the alt detector reaches a player, not even their own report
    hist, points = credit_history_points(db, target["id"])
    loans_ = db.execute("SELECT l.*, lu.username AS lender FROM loans l JOIN users lu ON lu.id = l.lender_id "
                        "WHERE l.borrower_id = ? AND l.accepted_at IS NOT NULL ORDER BY l.id DESC LIMIT 20",
                        (target["id"],)).fetchall()
    return render_template("credit.html", target=target, c=c, detail=detail, history=hist[-10:][::-1], points=points,
                           spark_n=len(hist), spark_first=hist[0]["score"] if hist else None,
                           spark_last=hist[-1]["score"] if hist else None, viewer_admin=bool(g.user["is_admin"]),
                           loans=loans_, full=full, mine=target["id"] == g.user["id"], cfg=credit_config(db),
                           CREDIT_MIN=credit.MIN_SCORE, CREDIT_MAX=credit.MAX_SCORE, now=now_str())


@app.get("/credit")
@login_required
@throttled
def my_credit():
    db = get_db()
    if g.user["is_admin"] or g.user["id"] == g.owner_id:
        return render_template("credit.html", target=g.user, c=None, mine=True, full=True)
    return _credit_page(db, g.user, True)


@app.get("/credit/<username>")
@login_required
@throttled
def user_credit(username):
    db = get_db()
    target = db.execute("SELECT * FROM users WHERE username = ? COLLATE NOCASE", (username,)).fetchone()
    if target is None or ((target["is_admin"] or target["id"] == g.owner_id) and not g.user["is_admin"]):
        abort(404)
    if target["id"] == g.user["id"]:
        return redirect(url_for("my_credit"))
    return _credit_page(db, target, bool(g.user["is_admin"]))


BORROWER_PAGE = 25
BORROWER_SORTS = {"score": "c.score DESC, u.username", "ontime": "c.ontime DESC, c.score DESC, u.username",
                  "recent": "(SELECT MAX(l.accepted_at) FROM loans l WHERE l.borrower_id = u.id) DESC, c.score DESC",
                  "new": "u.created_at DESC"}


def _int_arg(name, lo, hi):
    try:
        return max(lo, min(hi, int(request.args.get(name, ""))))
    except ValueError:
        return None


@app.get("/loans/borrowers")
@login_required
@throttled
def loan_borrowers():
    """Lenders browse players by credit score: filter by score range or tier, by whether they've repaid before and
    whether they're clear of overdue loans, and sort by score, on-time record or recent borrowing."""
    db = get_db()
    refresh_credit(db)
    q = request.args.get("q", "").strip()
    lo, hi = _int_arg("min", credit.MIN_SCORE, credit.MAX_SCORE), _int_arg("max", credit.MIN_SCORE, credit.MAX_SCORE)
    tier = request.args.get("tier", "")
    tiers = [name for name, _ in credit_config(db)["tiers"]]
    sort = request.args.get("sort", "score")
    sort = sort if sort in BORROWER_SORTS else "score"
    where, args = ["u.is_admin = 0", "u.id != ?", "u.id != ?"], [g.user["id"], g.owner_id or 0]
    if q:
        where.append("LOWER(u.username) LIKE ?")
        args.append(f"%{q.lower()}%")
    if lo is not None:
        where.append("c.score >= ?")
        args.append(lo)
    if hi is not None:
        where.append("c.score <= ?")
        args.append(hi)
    if tier in tiers:
        where.append("c.tier = ?")
        args.append(tier)
    if request.args.get("repaid"):
        where.append("c.ontime + c.late > 0")
    if request.args.get("clean"):
        where.append("NOT EXISTS (SELECT 1 FROM loans l WHERE l.borrower_id = u.id AND l.status = 'active' "
                     "AND l.due_at <= ?)")
        args.append(now_str())
    frm = "FROM users u JOIN user_credit c ON c.user_id = u.id WHERE " + " AND ".join(where)
    total = db.execute(f"SELECT COUNT(*) {frm}", args).fetchone()[0]
    pages = max(1, -(-total // BORROWER_PAGE))
    try:
        page = min(pages, max(1, int(request.args.get("page", 1))))
    except ValueError:
        page = 1
    rows = db.execute(
        f"SELECT u.id, u.username, u.created_at, u.held, c.score, c.tier, c.multiplier, c.thin, c.utilisation, "
        f"c.ontime, c.late, c.defaulted, c.frozen, c.updated_at, "
        f"(SELECT MAX(l.accepted_at) FROM loans l WHERE l.borrower_id = u.id) AS last_loan {frm} "
        f"ORDER BY {BORROWER_SORTS[sort]} LIMIT ? OFFSET ?", args + [BORROWER_PAGE, (page - 1) * BORROWER_PAGE]).fetchall()
    rows = [dict(r) for r in rows]
    stale = [r for r in rows if (datetime.now() - parse_dt(r["updated_at"])).total_seconds() > CREDIT_TTL]
    if stale:  # refresh just the page being shown, so the list never costs more than 25 re-scores
        books, cfg = open_book_values(db), credit_config(db)
        for r in stale:
            c = apply_credit(db, r["id"], "refresh", cfg, books)
            if c:
                r.update(score=c["score"], tier=c["tier"], multiplier=c["multiplier"], thin=c["thin"],
                         utilisation=c["utilisation"], ontime=c["ontime"], late=c["late"], defaulted=c["defaulted"])
    for r in rows:
        try:
            r["age_days"] = (datetime.now() - parse_dt(r["created_at"])).days
        except ValueError:
            r["age_days"] = 0
    return render_template("loan_borrowers.html", rows=rows, total=total, page=page, pages=pages, tiers=tiers,
                           view={"q": q, "min": lo, "max": hi, "tier": tier, "sort": sort,
                                 "repaid": bool(request.args.get("repaid")), "clean": bool(request.args.get("clean"))})


# ---------------------------------------------------------------- routes: admin

USER_PAGE = 25
USER_FILTERS = {"": "Everyone", "admins": "Admins", "banned": "Banned from trading",
                "muted": "Muted from commenting", "held": "Held for review", "flagged": "Flagged as suspicious",
                "high": "High risk", "approved": "Approved after review"}


def list_users(db):
    """The Admin → Users table: search by name, email or IP, one filter, 25 per page. Returns (rows, view-state).
    Each row has `peek`: whether this admin may see that person's email and IP (everyone except admins, who only the
    owner may look into)."""
    q = request.args.get("q", "").strip()
    flt = request.args.get("filter", "")
    flt = flt if flt in USER_FILTERS else ""
    try:
        page = max(1, int(request.args.get("upage", 1)))
    except ValueError:
        page = 1
    where, args = [], []
    if q:
        like = f"%{q.lower()}%"
        clauses, cargs = ["LOWER(u.username) LIKE ?"], [like]
        peek_sql, peek_args = ("1", []) if is_owner() else ("(u.is_admin = 0 AND u.id != ?)", [g.owner_id])
        clauses.append(f"({peek_sql} AND (LOWER(COALESCE(u.email, '')) LIKE ? "
                       "OR LOWER(COALESCE(u.email_canonical, '')) LIKE ? "
                       "OR u.id IN (SELECT user_id FROM login_events WHERE ip LIKE ?) "
                       "OR u.id IN (SELECT user_id FROM sightings WHERE kind = 'ip' AND value LIKE ?) "
                       "OR LOWER(COALESCE((SELECT email FROM login_challenges c WHERE c.username = u.username "
                       "COLLATE NOCASE), '')) LIKE ?))")
        cargs += peek_args + [like, like, f"{q}%", f"{q}%", like]
        where.append("(" + " OR ".join(clauses) + ")")
        args += cargs
    if flt == "admins":
        where.append("(u.is_admin = 1 OR u.id = ?)")
        args.append(g.owner_id)
    elif flt == "banned":
        where.append("tb.user_id IS NOT NULL")
    elif flt == "muted":
        where.append("cm.user_id IS NOT NULL")
    elif flt in ("held", "flagged", "approved"):
        where.append("r.status = ?")
        args.append(flt)
    elif flt == "high":
        where.append("r.score >= ?")
        args.append(security.HOLD_THRESHOLD)
    frm = ("FROM users u LEFT JOIN trade_bans tb ON tb.user_id = u.id "
           "LEFT JOIN comment_mutes cm ON cm.user_id = u.id LEFT JOIN user_risk r ON r.user_id = u.id "
           "LEFT JOIN user_credit uc ON uc.user_id = u.id "
           + ("WHERE " + " AND ".join(where) if where else ""))
    total = db.execute(f"SELECT COUNT(*) {frm}", args).fetchone()[0]
    pages = max(1, -(-total // USER_PAGE))
    page = min(page, pages)
    order = "r.score DESC, u.username" if flt in ("held", "flagged", "high") else "u.username"
    rows = db.execute(
        "SELECT u.*, (tb.user_id IS NOT NULL) AS banned, (cm.user_id IS NOT NULL) AS muted, "
        "r.score AS risk_score, r.status AS risk_status, uc.score AS credit_score, uc.tier AS credit_tier, "
        "(SELECT e.ip FROM login_events e WHERE e.user_id = u.id AND e.ip != '' ORDER BY e.id DESC LIMIT 1) AS last_ip, "
        "(SELECT c.email FROM login_challenges c WHERE c.username = u.username COLLATE NOCASE) AS pending_email "
        f"{frm} ORDER BY {order} LIMIT ? OFFSET ?", args + [USER_PAGE, (page - 1) * USER_PAGE]).fetchall()
    rows = [dict(r, peek=is_owner() or (not r["is_admin"] and r["id"] != g.owner_id)) for r in rows]
    return rows, {"q": q, "filter": flt, "page": page, "pages": pages, "total": total, "filters": USER_FILTERS}


SETTINGS_TTL = 15.0  # short TTL keeps multi-worker hosts (like PythonAnywhere) fresh while avoiding 4-5 reads/request
_settings_cache = {}


def _clear_settings_cache():
    _settings_cache.pop(DB_PATH, None)


def get_setting(db, key):
    now_t = time.time()
    entry = _settings_cache.get(DB_PATH)
    if entry and not app.config.get("TESTING") and now_t - entry[0] < SETTINGS_TTL:
        return entry[1].get(key, "")
    rows = {r["key"]: r["value"] for r in db.execute("SELECT key, value FROM site_settings")}
    _settings_cache[DB_PATH] = (now_t, rows)
    return rows.get(key, "")


@app.route("/admin")
@admin_required
def admin():
    db = get_db()
    markets = bundle_many(db, db.execute("SELECT * FROM markets WHERE status = 'open' ORDER BY closes_at").fetchall())
    settled = bundle_many(db, db.execute("SELECT * FROM markets WHERE status != 'open' ORDER BY resolved_at DESC").fetchall())
    users, user_view = list_users(db)
    proposals =[dict(p, outcomes=json.loads(p["outcomes"])) for p in db.execute(
        "SELECT p.*, u.username FROM proposals p JOIN users u ON u.id = p.user_id "
        "WHERE p.status = 'pending' ORDER BY p.id")]
    default_close = (datetime.now() + timedelta(days=7)).strftime("%Y-%m-%dT%H:%M")
    review_counts = {r["status"]: r["n"] for r in db.execute(
        "SELECT status, COUNT(*) AS n FROM user_risk WHERE status IN ('held', 'flagged') GROUP BY status")}
    job_tab_logs = db.execute(
        "SELECT js.*, u.username FROM job_shifts js JOIN users u ON u.id = js.user_id "
        "WHERE js.career IN ('quant', 'doctor') AND js.tab_leaves > 0 "
        "ORDER BY js.id DESC LIMIT 30"
    ).fetchall()
    return render_template("admin.html", markets=markets, settled=settled, users=users, uv=user_view,
                           proposals=proposals, default_close=default_close, review_counts=review_counts,
                           job_tab_logs=job_tab_logs, announcement=get_setting(db, "announcement"))


def read_market_form(f):
    """Validate a create/propose/review form. Returns (fields, error_message)."""
    question = f.get("question", "").strip()
    # "yesno" is the standard market; "overunder" bets on a number vs. a line;
    # "multi" (or no kind at all) takes the outcome list as typed.
    kind = f.get("kind")
    ou_line, ou_unit = None, ""
    line_step = line_min = line_max = None
    if kind == "movingline":
        ml, error = parse_moving_line_fields(f)
        if error:
            return None, error
        ou_line, ou_unit = ml["ou_line"], ml["ou_unit"]
        line_step, line_min, line_max = ml["line_step"], ml["line_min"], ml["line_max"]
        labels = ["Over", "Under"]
    elif kind == "overunder":
        ou_line, ou_unit, error = parse_ou(f)
        if error:
            return None, error
        labels = ou_labels(ou_line, ou_unit)
    else:
        labels = ["Yes", "No"] if kind == "yesno" else parse_outcome_lines(f.get("outcomes", ""))
    description = f.get("description", "").strip()
    try:
        closes_at = datetime.fromisoformat(f.get("closes_at", ""))
    except ValueError:
        closes_at = None
    if not question or len(question) > 200:
        return None, "Question is required (max 200 characters)."
    if not 2 <= len(labels) <= 8:
        return None, "Give 2–8 distinct outcomes, one per line."
    if len(description) < MIN_RULES_LENGTH:
        return None, (f"Say exactly how the result will be decided "
                      f"(at least {MIN_RULES_LENGTH} characters in the first rules box).")
    if closes_at is None or closes_at <= datetime.now():
        return None, "Pick a closing time in the future."
    category = f.get("category") if f.get("category") in CATEGORIES else "Other"
    stock_ticker = stock_date = None
    if category == STOCK_CATEGORY and kind == "overunder":  # these settle themselves from the closing price
        stock_ticker, stock_date, error = read_stock_fields(f, closes_at)
        if error:
            return None, error
    return {
        "question": question,
        "description": description[:2000],
        "rules_source": f.get("rules_source", "").strip()[:300],
        "rules_otherwise": f.get("rules_otherwise", "").strip()[:1000],
        "category": category,
        "closes_at": closes_at.strftime("%Y-%m-%d %H:%M:%S"),
        "labels": labels,
        "b": market_b(len(labels)),
        "ou_line": ou_line,
        "ou_unit": ou_unit,
        "line_step": line_step,
        "line_min": line_min,
        "line_max": line_max,
        "stock_ticker": stock_ticker,
        "stock_date": stock_date,
    }, None


def read_stake(f, labels):
    """The creator's opening bet from a form. Returns (outcome_index, amount, error)."""
    try:
        amount = cents(float(str(f.get("stake", "")).replace(",", "").strip()))
        if not math.isfinite(amount):
            raise ValueError
    except ValueError:
        return None, 0.0, f"Enter your opening bet (at least Ⓜ{CREATOR_MIN_BET:,.0f})."
    if amount < CREATOR_MIN_BET:
        return None, 0.0, f"Your opening bet must be at least Ⓜ{CREATOR_MIN_BET:,.0f}."
    try:
        pick = int(f.get("stake_pick", ""))
    except ValueError:
        pick = -1
    if not 0 <= pick < len(labels):
        return None, 0.0, "Pick which outcome your opening bet is on."
    return pick, amount, None


def place_creator_stake(db, mid, user_id, pick, amount):
    """The creator's opening bet: a normal trade on their own market (no entry fee, since they're the creator)."""
    m = db.execute("SELECT * FROM markets WHERE id = ?", (mid,)).fetchone()
    if is_moving_line(m):
        return execute_line_bet(db, user_id, mid, "over" if pick == 0 else "under", amount)
    outcome_id = get_outcomes(db, mid)[pick]["id"]
    return execute_trade(db, user_id, mid, outcome_id, "buy", amount)


@app.post("/admin/markets")
@admin_required
def admin_create():
    fields, error = read_market_form(request.form)
    if not error:
        pick, stake, error = read_stake(request.form, fields["labels"])
    if not error:
        error = overdue_block(get_db(), g.user["id"])
    if not error and g.user["balance"] + EPS < CREATION_FEE + stake:
        error = (f"You need Ⓜ{CREATION_FEE + stake:,.2f} (Ⓜ{CREATION_FEE:,.0f} fee + Ⓜ{stake:,.2f} opening bet) "
                 f"but have Ⓜ{g.user['balance']:,.2f}.")
    if error:
        flash(error, "error")
        return redirect(url_for("admin"))
    db = get_db()
    try:
        mid = create_market(db, fields["question"], fields["description"], fields["category"],
                            fields["closes_at"], fields["labels"], fields["b"], g.user["id"],
                            fields["rules_source"], fields["rules_otherwise"], fields["ou_line"], fields["ou_unit"],
                            charge_fee=True, stock_ticker=fields["stock_ticker"], stock_date=fields["stock_date"],
                            line_step=fields["line_step"], line_min=fields["line_min"], line_max=fields["line_max"])
    except TradeError as e:
        flash(str(e), "error")
        return redirect(url_for("admin"))
    try:
        place_creator_stake(db, mid, g.user["id"], pick, stake)
    except TradeError as e:  # e.g. balance changed in between; the market exists, the bet didn't go through
        log_audit("market.create", "market", mid, fields["question"])
        flash(f"Market created, but your opening bet failed: {e}", "error")
        return redirect(url_for("market", mid=mid))
    log_audit("market.create", "market", mid, fields["question"])
    flash(f"Market created. You paid the Ⓜ{CREATION_FEE:,.0f} creation fee and bet Ⓜ{stake:,.2f} on "
          f"“{fields['labels'][pick]}”.", "success")
    return redirect(url_for("market", mid=mid))


# ---------------------------------------------------------------- routes: proposals

MAX_PENDING_PROPOSALS = 5


@app.route("/propose", methods=["GET", "POST"])
@login_required
def propose():
    db = get_db()
    if request.method == "POST":
        pending = db.execute("SELECT COUNT(*) FROM proposals WHERE user_id = ? AND status = 'pending'",
                             (g.user["id"],)).fetchone()[0]
        fields, error = read_market_form(request.form)
        if pending >= MAX_PENDING_PROPOSALS:
            error = f"You already have {MAX_PENDING_PROPOSALS} proposals waiting. Wait for an admin to review them."
        elif rate_limited(("propose", g.user["id"]), *PROPOSE_LIMIT):
            error = "You've sent a lot of proposals in the last hour. Try again later."
        if not error:
            pick, stake, error = read_stake(request.form, fields["labels"])
        if not error:
            error = overdue_block(db, g.user["id"])
        if not error and g.user["balance"] + EPS < CREATION_FEE + stake:
            error = (f"Proposing costs Ⓜ{CREATION_FEE:,.0f} plus your Ⓜ{stake:,.2f} opening bet "
                     f"(Ⓜ{CREATION_FEE + stake:,.2f} total). You have Ⓜ{g.user['balance']:,.2f}.")
        if error:
            flash(error, "error")
            return render_template("propose.html", form=request.form, mine=my_proposals(db))
        db.execute("BEGIN IMMEDIATE")
        try:
            charged = db.execute("UPDATE users SET balance = ROUND(balance - ?, 2) WHERE id = ? AND balance >= ?",
                                 (CREATION_FEE + stake, g.user["id"], CREATION_FEE + stake - EPS)).rowcount
            if not charged:
                raise TradeError(f"Proposing costs Ⓜ{CREATION_FEE + stake:,.2f} including your opening bet.")
            db.execute("UPDATE users SET balance = ROUND(balance + ?, 2) WHERE id = ?", (stake, g.user["id"]))
            log_activity(db, g.user["id"], "fee", -CREATION_FEE, None, f"Market proposal fee: “{fields['question']}”")
            db.execute("UPDATE users SET balance = ROUND(balance - ?, 2) WHERE id = ?", (stake, g.user["id"]))
            log_activity(db, g.user["id"], "stake", -stake, None,
                         f"Opening bet held: Ⓜ{stake:,.2f} on “{fields['labels'][pick]}” for “{fields['question']}”")
            db.execute(
                "INSERT INTO proposals (user_id, question, description, category, outcomes, closes_at, created_at, "
                "rules_source, rules_otherwise, ou_line, ou_unit, line_step, line_min, line_max, fee, stake, stake_pick, stake_label, "
                "stock_ticker, stock_date) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (g.user["id"], fields["question"], fields["description"], fields["category"],
                 json.dumps(fields["labels"]), fields["closes_at"], now_str(),
                 fields["rules_source"], fields["rules_otherwise"], fields["ou_line"], fields["ou_unit"],
                 fields["line_step"], fields["line_min"], fields["line_max"], CREATION_FEE,
                 stake, pick, fields["labels"][pick], fields["stock_ticker"], fields["stock_date"]))
            db.execute("COMMIT")
        except TradeError as e:
            db.execute("ROLLBACK")
            flash(str(e), "error")
            return render_template("propose.html", form=request.form, mine=my_proposals(db))
        except Exception:
            db.execute("ROLLBACK")
            raise
        flash(f"Thanks! Your market was sent to the admins for approval. You paid the Ⓜ{CREATION_FEE:,.0f} fee, "
              f"and your Ⓜ{stake:,.2f} opening bet is held until it's approved.", "success")
        return redirect(url_for("propose"))
    return render_template("propose.html", form={}, mine=my_proposals(db))


def match_stake_pick(p, labels):
    """Which of the final outcomes the proposer's opening bet goes on, after any edits during review.
    Same name wins; otherwise a two-outcome market keeps the same side (Yes/Over first, No/Under second)."""
    lowered = [x.lower() for x in labels]
    if p["stake_label"].lower() in lowered:
        return lowered.index(p["stake_label"].lower())
    if len(labels) == 2 and len(json.loads(p["outcomes"])) == 2 and p["stake_pick"] in (0, 1):
        return p["stake_pick"]
    return None


def release_stake(db, p, reason):
    """Give a proposal's held opening bet back to the proposer. Must run inside a transaction."""
    if p["stake"] > 0:
        db.execute("UPDATE users SET balance = ROUND(balance + ?, 2) WHERE id = ?", (p["stake"], p["user_id"]))
        log_activity(db, p["user_id"], "stake", p["stake"], None, f"{reason}: “{p['question']}”")


def my_proposals(db):
    return [dict(p, outcomes=json.loads(p["outcomes"])) for p in db.execute(
        "SELECT * FROM proposals WHERE user_id = ? ORDER BY id DESC LIMIT 20", (g.user["id"],))]


@app.post("/propose/<int:pid>/withdraw")
@login_required
def withdraw_proposal(pid):
    db = get_db()
    db.execute("BEGIN IMMEDIATE")
    p = db.execute("SELECT * FROM proposals WHERE id = ? AND user_id = ? AND status = 'pending'",
                   (pid, g.user["id"])).fetchone()
    if p:
        db.execute("DELETE FROM proposals WHERE id = ?", (pid,))
        if p["fee"] > 0:
            db.execute("UPDATE users SET balance = ROUND(balance + ?, 2) WHERE id = ?", (p["fee"], g.user["id"]))
            log_activity(db, g.user["id"], "refund", p["fee"], None, f"Proposal withdrawn, fee refunded: “{p['question']}”")
        release_stake(db, p, "Proposal withdrawn, opening bet refunded")
    db.execute("COMMIT")
    if p:
        back = p["fee"] + p["stake"]
        flash("Proposal withdrawn." + (f" Ⓜ{back:,.2f} was refunded." if back > 0 else ""), "success")
    else:
        flash("That proposal can't be withdrawn.", "error")
    return redirect(url_for("propose"))


@app.route("/admin/proposals/<int:pid>", methods=["GET", "POST"])
@admin_required
def admin_review(pid):
    """Review a proposal: the admin can tweak any field, then approve (creates the market) or reject."""
    db = get_db()
    p = db.execute("SELECT p.*, u.username FROM proposals p JOIN users u ON u.id = p.user_id WHERE p.id = ?",
                   (pid,)).fetchone()
    if p is None:
        abort(404)
    if request.method == "POST":
        if p["status"] != "pending":
            flash("This proposal was already reviewed.", "error")
            return redirect(url_for("admin"))
        note = request.form.get("review_note", "").strip()[:500]
        if request.form.get("decision") == "reject":
            db.execute("BEGIN IMMEDIATE")
            done = db.execute("UPDATE proposals SET status = 'rejected', review_note = ?, reviewed_by = ?, "
                              "reviewed_at = ? WHERE id = ? AND status = 'pending'",
                              (note, g.user["id"], now_str(), pid)).rowcount
            if done:
                release_stake(db, p, "Proposal rejected, opening bet refunded")
            db.execute("COMMIT")
            if done:
                log_audit("proposal.reject", "proposal", pid, p["question"], note)
            flash("Proposal rejected." + (f" {p['username']}'s Ⓜ{p['stake']:,.2f} opening bet was refunded; "
                                          f"the Ⓜ{p['fee']:,.0f} fee is kept." if done and p["stake"] else ""),
                  "success")
            return redirect(url_for("admin") + "#proposals")
        fields, error = read_market_form(request.form)
        stake_pick = None
        if not error and p["stake"] > 0:
            stake_pick = match_stake_pick(p, fields["labels"])
            if stake_pick is None:
                error = (f"{p['username']}'s opening bet is on “{p['stake_label']}”, which isn't one of the outcomes "
                         "any more. Keep that outcome, or reject the proposal.")
        if error:
            flash(error, "error")
            return render_template("review_proposal.html", p=p, form=request.form)
        claimed = db.execute("UPDATE proposals SET status = 'approved', review_note = ?, reviewed_by = ?, "
                             "reviewed_at = ? WHERE id = ? AND status = 'pending'",
                             (note, g.user["id"], now_str(), pid)).rowcount
        if not claimed:  # another admin got there first
            flash("This proposal was already reviewed.", "error")
            return redirect(url_for("admin"))
        mid = create_market(db, fields["question"], fields["description"], fields["category"],
                            fields["closes_at"], fields["labels"], fields["b"], p["user_id"],
                            fields["rules_source"], fields["rules_otherwise"], fields["ou_line"], fields["ou_unit"],
                            stock_ticker=fields["stock_ticker"], stock_date=fields["stock_date"],
                            line_step=fields["line_step"], line_min=fields["line_min"], line_max=fields["line_max"])
        db.execute("UPDATE proposals SET market_id = ? WHERE id = ?", (mid, pid))
        bet_note = ""
        if p["stake"] > 0:
            db.execute("BEGIN IMMEDIATE")
            release_stake(db, p, "Opening bet released to place it")
            db.execute("COMMIT")
            try:
                place_creator_stake(db, mid, p["user_id"], stake_pick, p["stake"])
                bet_note = f" {p['username']}'s Ⓜ{p['stake']:,.2f} opening bet on “{fields['labels'][stake_pick]}” is placed."
            except TradeError as e:  # e.g. the proposer was banned meanwhile; they keep the refunded stake
                bet_note = f" {p['username']}'s opening bet couldn't be placed ({e}), so it was refunded."
        log_audit("proposal.approve", "proposal", pid, fields["question"],
                  f"By {p['username']}; market #{mid}." + (f" Note: {note}" if note else ""))
        flash(f"Approved! The market is now live. (Proposed by {p['username']}.){bet_note}", "success")
        return redirect(url_for("market", mid=mid))

    form = {"question": p["question"], "description": p["description"], "category": p["category"],
            "rules_source": p["rules_source"], "rules_otherwise": p["rules_otherwise"],
            "outcomes": "\n".join(json.loads(p["outcomes"])),
            "closes_at": parse_dt(p["closes_at"]).strftime("%Y-%m-%dT%H:%M")}
    if p["ou_line"] is not None:
        if "line_step" in p.keys() and p["line_step"] is not None:
            form.update(
                kind="movingline",
                ou_line=fmt_number(p["ou_line"]).replace(",", ""),
                ou_unit=p["ou_unit"],
                line_step=str(p["line_step"]),
                line_min="" if p["line_min"] is None else fmt_number(p["line_min"]).replace(",", ""),
                line_max="" if p["line_max"] is None else fmt_number(p["line_max"]).replace(",", ""),
            )
        else:
            form.update(kind="overunder", ou_line=fmt_number(p["ou_line"]).replace(",", ""), ou_unit=p["ou_unit"],
                        stock_ticker=p["stock_ticker"] or "", stock_date=p["stock_date"] or "")
    return render_template("review_proposal.html", p=p, form=form)


@app.post("/admin/markets/<int:mid>/propose-result")
@admin_required
def admin_propose_result(mid):
    db = get_db()
    m = db.execute("SELECT * FROM markets WHERE id = ?", (mid,)).fetchone()
    if m is None:
        abort(404)
    try:
        actual = None
        if m["ou_line"] is not None:
            # Over/Under: the admin enters the measured number and the winner follows from the line.
            try:
                actual = float(request.form.get("actual", "").replace(",", "").strip())
                if not math.isfinite(actual):
                    raise ValueError
            except ValueError:
                raise TradeError("Enter the actual number, like 87.3.")
            if actual == m["ou_line"] and not is_moving_line(m):
                raise TradeError(f"{ou_text(actual, m['ou_unit'])} is exactly on the line, so neither side wins "
                                 "(a “push”). Use Cancel & refund to give everyone their money back.")
            over, under = get_outcomes(db, mid)
            outcome_id = over["id"] if actual >= m["ou_line"] else under["id"]
        else:
            outcome_id = int(request.form.get("outcome_id", 0))
        propose_result(db, mid, outcome_id, g.user["id"])
        if actual is not None:
            db.execute("UPDATE markets SET ou_result = ? WHERE id = ?", (actual, mid))
        label = next((o["label"] for o in get_outcomes(db, mid) if o["id"] == outcome_id), "")
        log_audit("result.propose", "market", mid, m["question"], f"Proposed “{label}”.")
        flash(f"Result proposed. It finalizes in {DISPUTE_HOURS} hours unless someone disputes it.", "success")
    except (TradeError, ValueError) as e:
        flash(str(e) or "Pick a winning outcome.", "error")
    return redirect(referrer_or(url_for("market", mid=mid)))


def convert_to_over_under(db, market_id, line, unit, yes_means, admin_id):
    """Turn an open Yes/No market into Over/Under. Bets carry over: YES holders get the side that YES meant.
    Over becomes outcome 0 (swapping the price history to match if needed) and a dated clarification
    records the change."""
    db.execute("BEGIN IMMEDIATE")
    try:
        m = db.execute("SELECT * FROM markets WHERE id = ?", (market_id,)).fetchone()
        if m is None or m["status"] != "open" or m["proposed_outcome_id"] is not None:
            raise TradeError("Only open markets without a proposed result can be converted.")
        if m["ou_line"] is not None:
            raise TradeError("This market is already Over/Under.")
        outs = get_outcomes(db, market_id)
        if not is_binary([o["label"] for o in outs]):
            raise TradeError("Only Yes/No markets can be converted to Over/Under.")
        yes, no = outs
        over, under = (yes, no) if yes_means == "over" else (no, yes)
        over_label, under_label = ou_labels(line, unit)
        db.execute("UPDATE outcomes SET label = ?, position = 0 WHERE id = ?", (over_label, over["id"]))
        db.execute("UPDATE outcomes SET label = ?, position = 1 WHERE id = ?", (under_label, under["id"]))
        if over["id"] != yes["id"]:  # outcome order flipped, so flip the stored price history too
            for r in db.execute("SELECT id, prices FROM price_history WHERE market_id = ?", (market_id,)).fetchall():
                db.execute("UPDATE price_history SET prices = ? WHERE id = ?",
                           (json.dumps(json.loads(r["prices"])[::-1]), r["id"]))
        db.execute("UPDATE markets SET ou_line = ?, ou_unit = ? WHERE id = ?", (line, unit, market_id))
        text = ou_text(line, unit)
        note = (f"Converted to Over/Under {text}. YES bets became {over_label if yes_means == 'over' else under_label}"
                f" and NO bets became {under_label if yes_means == 'over' else over_label}. Over wins if the result is "
                f"above {text}, Under if below. Exactly {text} is a push and everyone is refunded.")
        db.execute("INSERT INTO clarifications (market_id, admin_id, body, created_at) VALUES (?, ?, ?, ?)",
                   (market_id, admin_id, note, now_str()))
        db.execute("COMMIT")
    except Exception:
        db.execute("ROLLBACK")
        raise


@app.post("/admin/markets/<int:mid>/convert-ou")
@admin_required
def admin_convert_ou(mid):
    line, unit, error = parse_ou(request.form)
    yes_means = request.form.get("yes_means")
    if not error and yes_means not in ("over", "under"):
        error = "Choose whether YES meant Over or Under."
    if error:
        flash(error, "error")
    else:
        try:
            convert_to_over_under(get_db(), mid, line, unit, yes_means, g.user["id"])
            log_audit("market.convert_ou", "market", mid, market_label(get_db(), mid),
                      f"Line {ou_text(line, unit)}; YES meant {yes_means}.")
            flash(f"Converted to Over/Under {ou_text(line, unit)}. Everyone's bets carried over.", "success")
        except TradeError as e:
            flash(str(e), "error")
    return redirect(url_for("market", mid=mid))


@app.post("/admin/markets/<int:mid>/stock")
@admin_required
def admin_stock(mid):
    """Move an Over/Under market to Stocks so it resolves from a closing price, update its ticker/date, or stop."""
    db = get_db()
    m = db.execute("SELECT * FROM markets WHERE id = ?", (mid,)).fetchone()
    if m is None:
        abort(404)
    try:
        if request.form.get("decision") == "off":
            stop_stock_market(db, mid, g.user["id"])
            log_audit("market.stock_off", "market", mid, m["question"], f"Was {m['stock_ticker']}.")
            flash("This market no longer resolves itself. Propose its result by hand.", "success")
        else:
            ticker, day, error = read_stock_fields(request.form, parse_dt(m["closes_at"]))
            error = error or check_ticker(ticker)
            if error:
                raise TradeError(error)
            set_stock_market(db, mid, ticker, day, g.user["id"])
            log_audit("market.stock", "market", mid, m["question"], f"{ticker} close on {day}.")
            flash(f"Moved to Stocks. It resolves itself from {ticker}'s close on {day}, and a clarification "
                  "explains the change.", "success")
    except TradeError as e:
        flash(str(e), "error")
    return redirect(url_for("market", mid=mid) + "#admin")


@app.post("/admin/markets/<int:mid>/result-action")
@admin_required
def admin_result_action(mid):
    """Confirm a disputed result right away, or take a proposed result back."""
    db = get_db()
    m = db.execute("SELECT * FROM markets WHERE id = ?", (mid,)).fetchone()
    if m is None:
        abort(404)
    try:
        if request.form.get("decision") == "retract":
            retract_result(db, mid)
            log_audit("result.retract", "market", mid, m["question"])
            flash("Proposed result withdrawn. You can propose a different one.", "success")
        elif request.form.get("decision") == "confirm":
            if m["proposed_outcome_id"] is None or not open_disputes(db, mid):
                raise TradeError("Only a disputed result needs confirming; others finalize on their own.")
            n = resolve_market(db, mid, m["proposed_outcome_id"], g.user["id"])
            log_audit("result.confirm", "market", mid, m["question"], f"Paid {n} winning position(s).")
            flash(f"Result confirmed. Paid out {n} winning position(s).", "success")
        else:
            raise TradeError("Unknown action.")
    except TradeError as e:
        flash(str(e), "error")
    return redirect(url_for("market", mid=mid))


@app.post("/admin/markets/<int:mid>/clarify")
@admin_required
def admin_clarify(mid):
    db = get_db()
    if db.execute("SELECT 1 FROM markets WHERE id = ?", (mid,)).fetchone() is None:
        abort(404)
    body = request.form.get("body", "").strip()
    if not 5 <= len(body) <= 500:
        flash("A clarification needs 5–500 characters.", "error")
    else:
        db.execute("INSERT INTO clarifications (market_id, admin_id, body, created_at) VALUES (?, ?, ?, ?)",
                   (mid, g.user["id"], body, now_str()))
        log_audit("market.clarify", "market", mid, market_label(db, mid), body)
        flash("Clarification added to the rules.", "success")
    return redirect(referrer_or(url_for("market", mid=mid)))


@app.post("/admin/markets/<int:mid>/cancel")
@admin_required
def admin_cancel(mid):
    try:
        label = market_label(get_db(), mid)
        cancel_market(get_db(), mid)
        log_audit("market.cancel", "market", mid, label)
        flash("Market cancelled and bets refunded.", "success")
    except TradeError as e:
        flash(str(e), "error")
    return redirect(referrer_or(url_for("admin")))


def parse_outcome_lines(text):
    labels = []
    for line in text.splitlines():
        line = line.strip()[:60]
        if line and line.lower() not in [x.lower() for x in labels]:
            labels.append(line)
    return labels


@app.route("/admin/markets/<int:mid>/edit", methods=["GET", "POST"])
@admin_required
def admin_edit(mid):
    """Edit a market. Text, category and closing time can always change. Once anyone has bet,
    outcomes can only be renamed (not added/removed) and liquidity is locked, so prices and payouts stay fair."""
    db = get_db()
    m = db.execute("SELECT * FROM markets WHERE id = ?", (mid,)).fetchone()
    if m is None:
        abort(404)
    outs = get_outcomes(db, mid)
    has_trades = db.execute("SELECT 1 FROM trades WHERE market_id = ? LIMIT 1", (mid,)).fetchone() is not None
    # The written rules lock once someone other than the creator has bet (the creator's own opening bet doesn't
    # count). Outcomes and the line lock once anyone has bet, since shares are tied to them.
    rules_locked = db.execute("SELECT 1 FROM trades WHERE market_id = ? AND user_id IS NOT ? LIMIT 1",
                              (mid, m["created_by"])).fetchone() is not None

    if request.method == "POST":
        f = request.form
        question = f.get("question", "").strip()
        try:
            closes_at = datetime.fromisoformat(f.get("closes_at", "")).strftime("%Y-%m-%d %H:%M:%S")
        except ValueError:
            closes_at = None
        is_ou = m["ou_line"] is not None
        ou_line, ou_unit, error = m["ou_line"], m["ou_unit"], None
        if is_ou and has_trades:  # the line is locked once anyone has bet; labels stay as they are
            renames = {o["id"]: o["label"] for o in outs}
            labels = list(renames.values())
        elif is_ou:
            ou_line, ou_unit, error = parse_ou(f)
            labels = ou_labels(ou_line, ou_unit) if not error else []
        elif has_trades:
            renames = {o["id"]: f.get(f"label_{o['id']}", "").strip()[:60] for o in outs}
            labels = list(renames.values())
        else:
            labels = parse_outcome_lines(f.get("outcomes", ""))
        if error:
            pass
        elif not question or len(question) > 200:
            error = "Question is required (max 200 characters)."
        elif closes_at is None:
            error = "Pick a valid closing time."
        elif (m["proposed_outcome_id"] is not None and m["status"] == "open"
              and datetime.fromisoformat(closes_at) > datetime.now()):
            error = "A result is proposed for this market. Withdraw it before moving the closing time later."
        elif not all(labels) or len({x.lower() for x in labels}) != len(labels):
            error = "Outcome names must be filled in and different from each other."
        elif not 2 <= len(labels) <= 8:
            error = "Give 2–8 distinct outcomes, one per line."
        if error:
            flash(error, "error")
            return redirect(url_for("admin_edit", mid=mid))

        db.execute("BEGIN IMMEDIATE")
        try:
            db.execute("UPDATE markets SET question = ?, category = ?, closes_at = ? WHERE id = ?",
                       (question, f.get("category") if f.get("category") in CATEGORIES else "Other", closes_at, mid))
            if not rules_locked:  # once others have bet the written rules are locked; use a clarification instead
                db.execute("UPDATE markets SET description = ?, rules_source = ?, rules_otherwise = ? WHERE id = ?",
                           (f.get("description", "").strip()[:2000], f.get("rules_source", "").strip()[:300],
                            f.get("rules_otherwise", "").strip()[:1000], mid))
            if has_trades:
                for oid, label in renames.items():
                    db.execute("UPDATE outcomes SET label = ? WHERE id = ?", (label, oid))
            else:
                b = market_b(len(labels))  # outcome count may have changed
                db.execute("UPDATE markets SET b = ?, ou_line = ?, ou_unit = ?, line_anchor = ?, line_pressure = 0 "
                           "WHERE id = ?", (b, ou_line, ou_unit if is_ou else "", ou_line, mid))
                if [o["label"] for o in outs] != labels:
                    db.execute("DELETE FROM outcomes WHERE market_id = ?", (mid,))
                    for i, label in enumerate(labels):
                        db.execute("INSERT INTO outcomes (market_id, label, position) VALUES (?, ?, ?)", (mid, label, i))
                if b != m["b"] or [o["label"] for o in outs] != labels:
                    db.execute("DELETE FROM price_history WHERE market_id = ?", (mid,))
                    snapshot_prices(db, mid, b)
            db.execute("COMMIT")
        except Exception:
            db.execute("ROLLBACK")
            raise
        log_audit("market.edit", "market", mid, question)
        flash("Market updated.", "success")
        return redirect(url_for("market", mid=mid))

    clarifications = db.execute("SELECT * FROM clarifications WHERE market_id = ? ORDER BY id", (mid,)).fetchall()
    ou_line_value = "" if m["ou_line"] is None else fmt_number(m["ou_line"]).replace(",", "")
    return render_template("edit_market.html", m=m, outcomes=outs, has_trades=has_trades, rules_locked=rules_locked,
                           clarifications=clarifications, ou_line_value=ou_line_value,
                           closes_value=parse_dt(m["closes_at"]).strftime("%Y-%m-%dT%H:%M"))


@app.post("/admin/markets/<int:mid>/delete")
@admin_required
def admin_delete(mid):
    try:
        row = get_db().execute("SELECT question, status FROM markets WHERE id = ?", (mid,)).fetchone()
        delete_market(get_db(), mid)
        log_audit("market.delete", "market", mid, row["question"], f"Status was {row['status']}.")
        flash("Market deleted.", "success")
    except TradeError as e:
        flash(str(e), "error")
    return redirect(url_for("admin"))


@app.post("/admin/markets/<int:mid>/block")
@admin_required
def admin_block(mid):
    db = get_db()
    if db.execute("SELECT 1 FROM markets WHERE id = ?", (mid,)).fetchone() is None:
        abort(404)
    name = request.form.get("username", "").strip()
    u = db.execute("SELECT id, username FROM users WHERE username = ?", (name,)).fetchone()
    if u is None:
        flash(f"No user named “{name}”.", "error")
    elif not can_manage(u["id"]):
        flash(NOT_ALLOWED, "error")
    else:
        refund = block_user_in_market(db, u["id"], mid)
        log_audit("market.block", "user", u["id"], u["username"],
                  f"Market #{mid}." + (f" Refunded Ⓜ{refund:,.2f}." if refund else ""))
        flash(f"{u['username']} can no longer bet on this market."
              + (f" Refunded Ⓜ{refund:,.2f} and removed their bets." if refund else ""), "success")
    return redirect(url_for("market", mid=mid) + "#admin")


@app.post("/admin/trades/<int:tid>/cancel")
@admin_required
def admin_cancel_trade(tid):
    db = get_db()
    t = db.execute("SELECT t.user_id, t.market_id, u.username FROM trades t JOIN users u ON u.id = t.user_id "
                   "WHERE t.id = ?", (tid,)).fetchone()
    if t is None:
        flash("That trade no longer exists.", "error")
        return back(url_for("admin"))
    mid = t["market_id"]
    if t["user_id"] != g.user["id"] and not can_manage(t["user_id"]):
        flash(NOT_ALLOWED, "error")
        return redirect(url_for("market", mid=mid) + "#trades")
    try:
        refund, row = cancel_trade(db, tid, "Refund (purchase cancelled by an admin)")
    except TradeError as e:
        flash(str(e), "error")
        return redirect(url_for("market", mid=mid) + "#trades")
    log_audit("market.cancel_trade", "user", t["user_id"], t["username"],
              f"Market #{mid}, trade #{tid}: {row['shares']:,.2f} × {row['label']}. Refunded Ⓜ{refund:,.2f}.")
    flash(f"Cancelled {t['username']}'s purchase of {row['shares']:,.2f} × {row['label']} "
          f"and refunded Ⓜ{refund:,.2f}.", "success")
    return redirect(url_for("market", mid=mid) + "#trades")


@app.post("/admin/markets/<int:mid>/unblock/<int:uid>")
@admin_required
def admin_unblock(mid, uid):
    db = get_db()
    u = db.execute("SELECT username FROM users WHERE id = ?", (uid,)).fetchone()
    if u is not None and not can_manage(uid):
        flash(NOT_ALLOWED, "error")
        return redirect(url_for("market", mid=mid) + "#admin")
    if db.execute("DELETE FROM market_blocks WHERE market_id = ? AND user_id = ?", (mid, uid)).rowcount and u:
        log_audit("market.unblock", "user", uid, u["username"], f"Market #{mid}.")
    flash("They can bet on this market again.", "success")
    return redirect(url_for("market", mid=mid) + "#admin")


@app.post("/admin/users/<int:uid>/trading")
@admin_required
def admin_trading(uid):
    db = get_db()
    u = db.execute("SELECT id, username FROM users WHERE id = ?", (uid,)).fetchone()
    if u is None:
        abort(404)
    if not can_manage(uid):
        flash(NOT_ALLOWED, "error")
    elif uid == g.owner_id:
        flash("The owner can't be banned from trading.", "error")
    elif db.execute("SELECT 1 FROM trade_bans WHERE user_id = ?", (uid,)).fetchone():
        db.execute("DELETE FROM trade_bans WHERE user_id = ?", (uid,))
        log_audit("user.unban", "user", uid, u["username"])
        flash(f"{u['username']} can trade again.", "success")
    else:
        refund = ban_user_from_trading(db, uid)
        log_audit("user.ban", "user", uid, u["username"], f"Refunded Ⓜ{refund:,.2f} from open bets.")
        flash(f"Trading turned off for {u['username']}."
              + (f" Refunded Ⓜ{refund:,.2f} from their open bets." if refund else ""), "success")
    return back(url_for("admin") + "#users")


@app.post("/admin/users/<int:uid>/grant")
@admin_required
def admin_grant(uid):
    try:
        amount = cents(float(request.form.get("amount", "")))
        if not math.isfinite(amount) or amount == 0 or abs(amount) > 100000:
            raise ValueError
    except ValueError:
        flash("Enter an amount between -100,000 and 100,000.", "error")
        return back(url_for("admin") + "#users")
    if not can_manage(uid):
        flash(NOT_ALLOWED, "error")
        return back(url_for("admin") + "#users")
    db = get_db()
    db.execute("BEGIN IMMEDIATE")
    before = db.execute("SELECT balance FROM users WHERE id = ?", (uid,)).fetchone()
    if before is None:
        db.execute("ROLLBACK")
        abort(404)
    db.execute("UPDATE users SET balance = MAX(0, ROUND(balance + ?, 2)) WHERE id = ?", (amount, uid))
    after = db.execute("SELECT balance FROM users WHERE id = ?", (uid,)).fetchone()[0]
    change = cents(after - before["balance"])  # can be less than asked if it would have gone below zero
    log_activity(db, uid, "admin", change, None, f"Balance adjusted by an admin ({g.user['username']})")
    shift_tax_mark(db, uid, change)  # not income, and a removal isn't a loss to write off
    db.execute("COMMIT")
    target = db.execute("SELECT username FROM users WHERE id = ?", (uid,)).fetchone()["username"]
    log_audit("user.grant", "user", uid, target, f"{'+' if change >= 0 else '−'}Ⓜ{abs(change):,.2f}")
    flash(f"Adjusted balance by {change:,.2f}.", "success")
    return back(url_for("admin") + "#users")


@app.post("/admin/users/<int:uid>/toggle-admin")
@admin_required
def admin_toggle(uid):
    if not is_owner():
        flash("Only the site owner can add or remove admins.", "error")
    elif uid == g.user["id"]:
        flash("You can't remove your own admin access.", "error")
    else:
        db = get_db()
        u = db.execute("SELECT username, is_admin FROM users WHERE id = ?", (uid,)).fetchone()
        if u is None:
            abort(404)
        db.execute("UPDATE users SET is_admin = 1 - is_admin WHERE id = ?", (uid,))
        log_audit("user.admin_off" if u["is_admin"] else "user.admin_on", "user", uid, u["username"])
    return back(url_for("admin") + "#users")


def delete_account(db, user_id):
    """Remove an account. Their bets in unresolved markets are reversed and refunded first (so prices go back
    to what they'd have been); payouts from settled markets stay with whoever got them. Returns the amount
    reversed. Raises TradeError if the account can't be deleted safely."""
    db.execute("BEGIN IMMEDIATE")
    try:
        if db.execute("SELECT 1 FROM disputes WHERE user_id = ? AND handled_at IS NULL", (user_id,)).fetchone():
            raise TradeError("They have an open dispute on a proposed result. Confirm or change that result "
                             "first, then delete the account.")
        running = db.execute("SELECT id FROM markets WHERE created_by = ? AND status = 'open' ORDER BY id LIMIT 1",
                             (user_id,)).fetchone()
        if running:
            raise TradeError(f"They created market #{running['id']}, which is still running. "
                             "Resolve or cancel it first.")
        if db.execute("SELECT 1 FROM loans WHERE status = 'active' AND (lender_id = ? OR borrower_id = ?)",
                      (user_id, user_id)).fetchone():
            raise TradeError("They have a loan that hasn't been paid back yet (as lender or borrower). "
                             "Wait until it's repaid, then delete the account.")
        for l in db.execute("SELECT * FROM loans WHERE status = 'offered' AND (lender_id = ? OR borrower_id = ?)",
                            (user_id, user_id)).fetchall():
            close_loan_offer(db, l, "cancelled", "Loan offer cancelled (account deleted)")
        db.execute("DELETE FROM user_careers WHERE user_id = ?", (user_id,))
        db.execute("DELETE FROM job_shifts WHERE user_id = ?", (user_id,))
        db.execute("DELETE FROM loan_auto_rules WHERE user_id = ?", (user_id,))
        db.execute("DELETE FROM user_weekly_awards WHERE user_id = ?", (user_id,))
        db.execute("DELETE FROM loan_requests WHERE borrower_id = ?", (user_id,))
        db.execute("DELETE FROM loans WHERE lender_id = ? OR borrower_id = ?", (user_id, user_id))
        reversed_total = 0.0
        for r in db.execute("SELECT DISTINCT market_id FROM trades WHERE user_id = ? ORDER BY market_id",
                            (user_id,)).fetchall():
            reversed_total += refund_user_in_market(db, user_id, r["market_id"], "Refund (account deleted)")
        db.execute("UPDATE brackets SET created_by = NULL WHERE created_by = ?", (user_id,))
        for table in ("market_stars", "bracket_entries", "casino_games", "line_bets", "lottery_tickets", "limit_orders", "positions", "trades", "comments", "disputes", "market_blocks", "market_entries",
                      "activity", "comment_mutes", "trade_bans", "proposals"):
            db.execute(f"DELETE FROM {table} WHERE user_id = ?", (user_id,))
        db.execute("DELETE FROM market_entries WHERE creator_id = ?", (user_id,))
        db.execute("UPDATE proposals SET reviewed_by = NULL WHERE reviewed_by = ?", (user_id,))
        db.execute("UPDATE markets SET created_by = NULL WHERE created_by = ?", (user_id,))
        db.execute("UPDATE markets SET proposed_by = NULL WHERE proposed_by = ?", (user_id,))
        db.execute("UPDATE markets SET resolved_by = NULL WHERE resolved_by = ?", (user_id,))
        db.execute("UPDATE clarifications SET admin_id = NULL WHERE admin_id = ?", (user_id,))
        # their emails stay blocked (so the same inbox can't make a fresh account) until an admin releases them
        gone = db.execute("SELECT username, email_canonical FROM users WHERE id = ?", (user_id,)).fetchone()
        db.execute("UPDATE email_ledger SET status = 'deleted' WHERE status = 'active' "
                   "AND (first_username = ? COLLATE NOCASE OR canonical = ?)", (gone["username"], gone["email_canonical"]))
        db.execute("DELETE FROM user_risk WHERE user_id = ?", (user_id,))
        db.execute("DELETE FROM user_credit WHERE user_id = ?", (user_id,))
        db.execute("DELETE FROM credit_history WHERE user_id = ?", (user_id,))
        if db.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'credit_events'").fetchone():
            db.execute("DELETE FROM credit_events WHERE user_id = ?", (user_id,))  # left over from the older credit system
        db.execute("DELETE FROM login_challenges WHERE username = ? COLLATE NOCASE", (gone["username"],))
        db.execute("DELETE FROM users WHERE id = ?", (user_id,))
        db.execute("COMMIT")
        return cents(reversed_total)
    except Exception:
        db.execute("ROLLBACK")
        raise


@app.get("/admin/users/<int:uid>")
@admin_required
def admin_user(uid):
    db = get_db()
    u = db.execute("SELECT u.*, (tb.user_id IS NOT NULL) AS banned, (cm.user_id IS NOT NULL) AS muted "
                   "FROM users u LEFT JOIN trade_bans tb ON tb.user_id = u.id "
                   "LEFT JOIN comment_mutes cm ON cm.user_id = u.id WHERE u.id = ?", (uid,)).fetchone()
    if u is None:
        abort(404)
    manageable = can_manage(uid)
    return render_template("admin_user.html", u=u, manageable=manageable, me=u["id"] == g.user["id"],
                           is_target_owner=u["id"] == g.owner_id,
                           ident=user_identity(db, u) if manageable else None, catalog=eventlog.EVENTS,
                           **admin_user_credit(db, u, manageable))


def admin_user_credit(db, u, manageable):
    """The credit card on a user's admin page: the stored score, its history and their loans on both sides."""
    if not manageable or u["is_admin"] or u["id"] == g.owner_id:
        return {"cred": None}
    c = get_credit(db, u["id"], max_age=60)
    hist, points = credit_history_points(db, u["id"])
    loans_ = db.execute("SELECT l.*, lu.username AS lender, bu.username AS borrower FROM loans l "
                        "JOIN users lu ON lu.id = l.lender_id LEFT JOIN users bu ON bu.id = l.borrower_id "
                        "WHERE (l.borrower_id = ? OR l.lender_id = ?) AND l.status IN ('active', 'repaid', 'forgiven') "
                        "ORDER BY l.id DESC LIMIT 15", (u["id"], u["id"])).fetchall()
    return {"cred": c, "cred_detail": credit_limit_detail(db, u["id"], credit_row=c), "cred_history": hist,
            "cred_points": points, "cred_loans": loans_, "CREDIT_MAX_ADJUST": credit_config(db)["max_adjust"]}


def user_action_error(db, uid, action):
    """The one set of rules for who an admin may act on. Returns (user row or None, reason it's refused or None).
    Used by the single-user pages and by bulk actions, so a bulk action can never do what the page wouldn't."""
    u = db.execute("SELECT id, username, is_admin FROM users WHERE id = ?", (uid,)).fetchone()
    if u is None:
        return None, "no such account"
    if uid == g.user["id"]:
        return u, "You can't delete your own account." if action == "delete" else "You can't do that to your own account."
    if uid == g.owner_id:
        return u, "The owner's account can't be deleted." if action == "delete" else "Nobody can do that to the owner."
    if not can_manage(uid):
        return u, NOT_ALLOWED
    if u["is_admin"] and action == "delete":
        return u, "Remove their admin role before deleting the account."
    if u["is_admin"] and action in ("hold", "approve", "rescan"):
        return u, "Admins aren't scored or held."
    return u, None


@app.post("/admin/users/<int:uid>/delete")
@admin_required
def admin_delete_user(uid):
    db = get_db()
    u, error = user_action_error(db, uid, "delete")
    if u is None:
        abort(404)
    if error:
        flash(error, "error")
    else:
        try:
            amount = delete_account(db, uid)
        except TradeError as e:
            flash(str(e), "error")
            return redirect(url_for("admin_user", uid=uid))
        log_audit("user.delete", "user", uid, u["username"], f"Open bets reversed (Ⓜ{amount:,.2f}).")
        flash(f"Deleted {u['username']}'s account." + (f" Reversed Ⓜ{amount:,.2f} of open bets." if amount else ""),
              "success")
        return redirect(url_for("admin") + "#users")
    return redirect(url_for("admin_user", uid=uid))


def _moderated_comment(cid):
    """Load a comment for moderation, or None (with a flash) if it's gone or the admin may not act on it."""
    c = get_db().execute("SELECT c.*, u.username FROM comments c JOIN users u ON u.id = c.user_id WHERE c.id = ?",
                         (cid,)).fetchone()
    if c is None:
        flash("That comment no longer exists.", "error")
    elif c["user_id"] != g.user["id"] and not can_manage(c["user_id"]):
        flash(NOT_ALLOWED, "error")
        return None
    return c


def _comment_detail(c):
    body = c["body"] if len(c["body"]) <= 80 else c["body"][:80] + "…"
    return f"Market #{c['market_id']}: “{body}”"


@app.post("/admin/comments/<int:cid>/hide")
@admin_required
def admin_hide_comment(cid):
    c = _moderated_comment(cid)
    if c is None:
        return redirect(url_for("index"))
    hide = not c["hidden"]
    get_db().execute("UPDATE comments SET hidden = ? WHERE id = ?", (int(hide), cid))
    log_audit("comment.hide" if hide else "comment.unhide", "comment", cid, c["username"], _comment_detail(c))
    flash("Comment hidden." if hide else "Comment restored.", "success")
    return redirect(url_for("market", mid=c["market_id"]) + "#discussion")


@app.post("/admin/comments/<int:cid>/delete")
@admin_required
def admin_delete_comment(cid):
    c = _moderated_comment(cid)
    if c:
        get_db().execute("DELETE FROM comments WHERE id = ?", (cid,))
        log_audit("comment.delete", "comment", cid, c["username"], _comment_detail(c))
        flash("Comment deleted.", "success")
        return redirect(url_for("market", mid=c["market_id"]) + "#discussion")
    return redirect(url_for("index"))


@app.post("/admin/markets/<int:mid>/close")
@admin_required
def admin_close_early(mid):
    db = get_db()
    m = db.execute("SELECT * FROM markets WHERE id = ?", (mid,)).fetchone()
    if m is None:
        abort(404)
    if m["status"] != "open":
        flash("Only unresolved markets can be closed.", "error")
    elif market_state(m) != "open":
        flash("Betting is already closed on this market.", "error")
    else:
        db.execute("UPDATE markets SET closes_at = ? WHERE id = ?", (now_str(), mid))
        log_audit("market.close_early", "market", mid, m["question"])
        flash("Betting closed. You can propose a result now.", "success")
    return redirect(url_for("market", mid=mid))


@app.post("/admin/markets/<int:mid>/reopen")
@admin_required
def admin_reopen(mid):
    db = get_db()
    m = db.execute("SELECT * FROM markets WHERE id = ?", (mid,)).fetchone()
    if m is None:
        abort(404)
    try:
        closes = datetime.fromisoformat(request.form.get("closes_at", ""))
    except ValueError:
        closes = None
    if closes is None:
        flash("Pick a valid closing time.", "error")
    elif closes <= datetime.now():
        flash("Pick a closing time in the future.", "error")
    elif m["status"] != "open":
        flash("Only unresolved markets can be reopened.", "error")
    elif m["proposed_outcome_id"] is not None:
        flash("A result is proposed for this market. Withdraw it before reopening betting.", "error")
    elif market_state(m) != "closed":
        flash("Betting is still open on this market.", "error")
    else:
        stamp = closes.strftime("%Y-%m-%d %H:%M:%S")
        db.execute("UPDATE markets SET closes_at = ? WHERE id = ?", (stamp, mid))
        log_audit("market.reopen", "market", mid, m["question"], f"New closing time {stamp}")
        flash("Betting reopened.", "success")
    return redirect(url_for("market", mid=mid))


@app.post("/admin/markets/<int:mid>/feature")
@admin_required
def admin_feature(mid):
    db = get_db()
    m = db.execute("SELECT * FROM markets WHERE id = ?", (mid,)).fetchone()
    if m is None:
        abort(404)
    now_featured = not m["featured"]
    db.execute("UPDATE markets SET featured = ? WHERE id = ?", (int(now_featured), mid))
    log_audit("market.feature" if now_featured else "market.unfeature", "market", mid, m["question"])
    flash("Market featured: it now appears first on the home page." if now_featured
          else "Market removed from featured.", "success")
    return redirect(url_for("market", mid=mid))


ANNOUNCEMENT_MAX = 300


def winter_theme_enabled(db):
    """True when the seasonal winter theme is enabled site-wide (default on; toggleable in Admin or via env)."""
    if os.environ.get("MAMS_WINTER_THEME", "").strip().lower() in ("0", "false", "off", "no"):
        return False
    val = get_setting(db, "winter_theme")
    return val != "off"


@app.post("/admin/winter-theme")
@admin_required
def admin_winter_theme():
    db = get_db()
    new_val = "off" if winter_theme_enabled(db) else "on"
    set_setting(db, "winter_theme", new_val)
    log_audit("site.winter_theme", "site", "winter_theme", "Winter theme", f"Turned {new_val}")
    flash(f"Winter seasonal theme turned {new_val} site-wide.", "success")
    return redirect(url_for("admin") + "#seasonal-theme")


def casino_enabled(db):
    """The casino is on unless an admin turned it off (or MAMS_CASINO=0)."""
    if os.environ.get("MAMS_CASINO", "").strip().lower() in ("0", "false", "off", "no"):
        return False
    return get_setting(db, "casino") != "off"


@app.post("/admin/casino")
@admin_required
def admin_casino():
    db = get_db()
    new_val = "off" if casino_enabled(db) else "on"
    set_setting(db, "casino", new_val)
    log_audit("site.casino", "site", "casino", "Casino", f"Turned {new_val}")
    flash(f"Casino turned {new_val}." + (" Any blackjack hand already dealt can still be finished." if new_val == "off" else ""),
          "success")
    return redirect(url_for("admin") + "#casino")


@app.post("/admin/announcement")
@admin_required
def admin_announcement():
    db = get_db()
    text = "" if request.form.get("clear") else request.form.get("text", "").strip()
    if len(text) > ANNOUNCEMENT_MAX:
        flash(f"Keep the announcement under {ANNOUNCEMENT_MAX} characters.", "error")
    elif text:
        db.execute("INSERT INTO site_settings (key, value, updated_at) VALUES ('announcement', ?, ?) "
                   "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
                   (text, now_str()))
        _clear_settings_cache()
        log_audit("site.announcement", "site", "announcement", "Announcement", text)
        flash("Announcement published.", "success")
    else:
        db.execute("DELETE FROM site_settings WHERE key = 'announcement'")
        _clear_settings_cache()
        log_audit("site.announcement", "site", "announcement", "Announcement", "(cleared)")
        flash("Announcement cleared.", "success")
    return redirect(url_for("admin") + "#announcement")


@app.post("/admin/users/<int:uid>/comment-mute")
@admin_required
def admin_comment_mute(uid):
    db = get_db()
    u = db.execute("SELECT id, username FROM users WHERE id = ?", (uid,)).fetchone()
    if u is None:
        abort(404)
    if not can_manage(uid):
        flash(NOT_ALLOWED, "error")
    elif uid == g.owner_id:
        flash("The owner can't be muted.", "error")
    elif db.execute("DELETE FROM comment_mutes WHERE user_id = ?", (uid,)).rowcount:
        log_audit("user.comment_unmute", "user", uid, u["username"])
        flash(f"{u['username']} can comment again.", "success")
    else:
        db.execute("INSERT INTO comment_mutes (user_id, created_at) VALUES (?, ?)", (uid, now_str()))
        log_audit("user.comment_mute", "user", uid, u["username"])
        flash(f"{u['username']} can no longer comment.", "success")
    return back(url_for("admin_user", uid=uid))


AUDIT_PAGE = 50


@app.get("/admin/loans")
@admin_required
def admin_loans():
    db = get_db()
    rows = db.execute("SELECT l.*, lu.username AS lender, bu.username AS borrower FROM loans l "
                      "JOIN users lu ON lu.id = l.lender_id LEFT JOIN users bu ON bu.id = l.borrower_id "
                      "WHERE l.status IN ('offered', 'active') ORDER BY l.status = 'offered', l.due_at, l.id").fetchall()
    loans_ = [{"l": l, "default": in_default(db, l), "overdue": l["status"] == "active" and l["due_at"] <= now_str(),
               "grace_end": loan_grace_end(db, l) if l["status"] == "active" else None} for l in rows]
    return render_template("admin_loans.html", loans=loans_, now=now_str(), LOAN_MAX_DAYS=LOAN_MAX_DAYS)


def _admin_loan_action(lid, action):
    """Run `action(db, loan)` inside a transaction on a loan that's offered or running; it returns (audit key, detail)."""
    db = get_db()
    db.execute("BEGIN IMMEDIATE")
    try:
        loan = db.execute("SELECT l.*, lu.username AS lender, bu.username AS borrower FROM loans l "
                          "JOIN users lu ON lu.id = l.lender_id LEFT JOIN users bu ON bu.id = l.borrower_id "
                          "WHERE l.id = ?", (lid,)).fetchone()
        if loan is None or loan["status"] not in ("offered", "active"):
            raise TradeError("That loan isn't open any more.")
        result = action(db, loan)
        db.execute("COMMIT")
    except TradeError as e:
        db.execute("ROLLBACK")
        flash(str(e), "error")
        return back(url_for("admin_loans"))
    except Exception:
        db.execute("ROLLBACK")
        raise
    key, detail, message = result
    log_audit(key, "loan", lid, f"{loan['lender']} → {loan['borrower'] or 'anyone'}", detail)
    rescore_credit(db, loan["borrower_id"], loan["lender_id"], reason=key)
    flash(message, "success")
    return back(url_for("admin_loans"))


@app.post("/admin/loans/<int:lid>/forgive")
@admin_required
def admin_loan_forgive(lid):
    def do(db, loan):
        if loan["status"] != "active":
            raise TradeError("Only a running loan can be forgiven. Cancel the offer instead.")
        db.execute("UPDATE loans SET status = 'forgiven', closed_at = ? WHERE id = ?", (now_str(), lid))
        by = g.user["username"]
        log_activity(db, loan["borrower_id"], "loan", 0, None,
                     f"Loan from {loan['lender']} forgiven by an admin ({by}): Ⓜ{loan['owed']:,.2f} written off")
        log_activity(db, loan["lender_id"], "loan", 0, None,
                     f"Loan to {loan['borrower']} forgiven by an admin ({by}): Ⓜ{loan['owed']:,.2f} written off")
        return "loan.forgive", f"Ⓜ{loan['owed']:,.2f} written off", "Loan forgiven."
    return _admin_loan_action(lid, do)


@app.post("/admin/loans/<int:lid>/extend")
@admin_required
def admin_loan_extend(lid):
    try:
        days = int(request.form.get("days", ""))
        if not 1 <= days <= LOAN_MAX_DAYS:
            raise ValueError
    except ValueError:
        flash(f"Enter a number of days from 1 to {LOAN_MAX_DAYS}.", "error")
        return back(url_for("admin_loans"))

    def do(db, loan):
        if loan["status"] != "active":
            raise TradeError("Only a running loan can be extended.")
        # from the later of now and the old date, so an extension on an overdue loan gives the borrower real time
        start = max(parse_dt(loan["due_at"]), datetime.now())
        due = (start + timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
        db.execute("UPDATE loans SET due_at = ? WHERE id = ?", (due, lid))
        return "loan.extend", f"{days} more days, now due {due}", f"Due date moved to {due}."
    return _admin_loan_action(lid, do)


@app.post("/admin/loans/<int:lid>/cancel")
@admin_required
def admin_loan_cancel(lid):
    def do(db, loan):
        if loan["status"] != "offered":
            raise TradeError("Only an offer nobody has taken can be cancelled.")
        close_loan_offer(db, loan, "cancelled", f"Loan offer cancelled by an admin ({g.user['username']})")
        return "loan.cancel", f"Ⓜ{loan['principal']:,.2f} returned to {loan['lender']}", "Offer cancelled and refunded."
    return _admin_loan_action(lid, do)


# ---------------------------------------------------------------- routes: admin credit

CREDIT_FLAGS = {"": "Everyone", "default": "In default", "overdue": "Has an overdue loan", "thin": "New borrowers",
                "frozen": "Borrowing frozen", "adjusted": "Manually adjusted", "override": "Fixed limit",
                "held": "Held for review", "nearlimit": "Over 90% of limit"}
CREDIT_ADMIN_SORTS = {"score": "c.score DESC, u.username", "low": "c.score, u.username", "name": "u.username",
                      "use": "c.utilisation DESC", "updated": "c.updated_at DESC"}
CREDIT_PAGE = 25


def credit_form_config(form, base):
    """A credit config built from the settings form (weights as percentages), on top of `base`. Raises TradeError on
    garbage."""
    cfg = json.loads(json.dumps(base))
    try:
        cfg["weights"] = {k: float(form.get(f"w_{k}", "")) / 100 for k in cfg["weights"]}
        cfg["tiers"] = [[name, int(form.get(f"t_{i}", floor))] for i, (name, floor) in enumerate(cfg["tiers"])]
        cfg["multiplier"] = [[int(form.get(f"mx_{i}", x)), float(form.get(f"my_{i}", y))]
                             for i, (x, y) in enumerate(cfg["multiplier"])]
        for key in ("default_cap", "overdue_cap", "held_cap"):
            cfg[key] = int(form.get(key, cfg[key]))
        cfg["half_life"] = float(form.get("half_life", cfg["half_life"]))
    except ValueError:
        raise TradeError("Fill in every setting with a number.")
    if not 7 <= cfg["half_life"] <= 365:
        raise TradeError("The half-life must be between 7 and 365 days.")
    if any(not credit.MIN_SCORE <= cfg[k] <= credit.MAX_SCORE for k in ("default_cap", "overdue_cap", "held_cap")):
        raise TradeError(f"Caps must be between {credit.MIN_SCORE} and {credit.MAX_SCORE}.")
    errors = credit.validate_config(cfg)
    if errors:
        raise TradeError(" ".join(errors))
    return cfg


def recompute_all_credit(db, cfg=None, reason="recompute", dry=False):
    """Re-score every player. With dry=True nothing is stored: returns {uid: (score, tier)} under `cfg`."""
    cfg = cfg or credit_config(db)
    books = open_book_values(db)
    ids = [r["id"] for r in db.execute("SELECT id FROM users WHERE is_admin = 0 AND id != ?", (owner_id(db) or 0,))]
    out = {}
    for uid in ids:
        if dry:
            cur = db.execute("SELECT adjust FROM user_credit WHERE user_id = ?", (uid,)).fetchone()
            r = credit_compute(db, uid, cfg, books, cur["adjust"] if cur else 0)
            out[uid] = (r["score"], r["tier"])
        else:
            c = apply_credit(db, uid, reason, cfg, books)
            out[uid] = (c["score"], c["tier"]) if c else None
    return out


def _tier_counts(pairs, cfg):
    counts = {name: 0 for name, _ in cfg["tiers"]}
    for score, tier in pairs:
        if tier in counts:
            counts[tier] += 1
    return counts


def admin_credit_data(db):
    """Everything the credit console shows above the table: KPIs, tier counts and the three watchlists."""
    cfg = credit_config(db)
    now = now_str()
    scores = [r["score"] for r in db.execute("SELECT c.score FROM user_credit c JOIN users u ON u.id = c.user_id "
                                             "ORDER BY c.score")]
    n = len(scores)
    due = db.execute("SELECT * FROM loans WHERE accepted_at IS NOT NULL AND status IN ('active', 'repaid', 'forgiven') "
                     "AND due_at BETWEEN ? AND ?", ((datetime.now() - timedelta(days=30)).strftime("%Y-%m-%d %H:%M:%S"),
                                                     now)).fetchall()
    bad = sum(1 for l in due if l["status"] == "forgiven" or in_default(db, l))
    kpis = {
        "players": n, "avg": round(sum(scores) / n) if n else 0, "median": scores[n // 2] if n else 0,
        "outstanding": db.execute("SELECT COALESCE(SUM(owed), 0) FROM loans WHERE status = 'active'").fetchone()[0],
        "default_rate": (bad / len(due)) if due else 0.0, "due_30": len(due),
        "in_default": db.execute("SELECT COUNT(*) FROM user_credit WHERE defaulted > 0").fetchone()[0],
        "overdue": db.execute("SELECT COUNT(DISTINCT borrower_id) FROM loans WHERE status = 'active' AND due_at <= ?",
                              (now,)).fetchone()[0],
        "frozen": db.execute("SELECT COUNT(*) FROM user_credit WHERE frozen = 1").fetchone()[0],
        "thin": db.execute("SELECT COUNT(*) FROM user_credit WHERE thin = 1").fetchone()[0],
        "adjusted": db.execute("SELECT COUNT(*) FROM user_credit WHERE adjust != 0").fetchone()[0]}
    tiers = _tier_counts(((r["score"], r["tier"]) for r in db.execute("SELECT score, tier FROM user_credit")), cfg)
    # biggest drops in the last 7 days: the latest score against the last one before the window (or the first in it)
    cutoff = (datetime.now() - timedelta(days=7)).strftime("%Y-%m-%d %H:%M:%S")
    drops = []
    for r in db.execute("SELECT h.user_id, u.username, MIN(h.id) AS first_id, MAX(h.id) AS last_id FROM credit_history h "
                        "JOIN users u ON u.id = h.user_id WHERE h.created_at >= ? GROUP BY h.user_id", (cutoff,)):
        before = db.execute("SELECT score FROM credit_history WHERE user_id = ? AND created_at < ? ORDER BY id DESC LIMIT 1",
                            (r["user_id"], cutoff)).fetchone()
        start = before["score"] if before else db.execute("SELECT score FROM credit_history WHERE id = ?",
                                                          (r["first_id"],)).fetchone()["score"]
        end = db.execute("SELECT score, tier FROM credit_history WHERE id = ?", (r["last_id"],)).fetchone()
        if start - end["score"] >= 15:
            drops.append({"id": r["user_id"], "username": r["username"], "from": start, "to": end["score"],
                          "tier": end["tier"], "drop": start - end["score"]})
    drops = sorted(drops, key=lambda d: -d["drop"])[:10]
    # possible credit farming: a borrower whose repaid volume is mostly to lenders the alt detector links to them
    links = {}
    for r in db.execute("SELECT user_id, links FROM user_risk WHERE links != '{}'"):
        try:
            links[r["user_id"]] = {int(k) for k in json.loads(r["links"])}
        except ValueError:
            pass
    vol = {}
    for l in db.execute("SELECT borrower_id, lender_id, repaid FROM loans WHERE status = 'repaid' AND borrower_id IS NOT NULL"):
        b = l["borrower_id"]
        linked = l["lender_id"] in links.get(b, set()) or b in links.get(l["lender_id"], set())
        t, k = vol.get(b, (0.0, 0.0))
        vol[b] = (t + l["repaid"], k + (l["repaid"] if linked else 0.0))
    names = {r["id"]: r["username"] for r in db.execute("SELECT id, username FROM users")}
    farming = sorted(({"id": b, "username": names.get(b, "?"), "volume": t, "linked": k, "share": k / t}
                      for b, (t, k) in vol.items() if t >= 50 and k / t >= 0.5), key=lambda f: -f["linked"])[:10]
    near = db.execute("SELECT u.id, u.username, c.score, c.tier, c.utilisation, "
                      "(SELECT COALESCE(SUM(owed), 0) FROM loans l WHERE l.borrower_id = u.id AND l.status = 'active') AS owed "
                      "FROM user_credit c JOIN users u ON u.id = c.user_id WHERE c.utilisation >= 0.9 "
                      "ORDER BY c.utilisation DESC LIMIT 10").fetchall()
    return {"cfg": cfg, "kpis": kpis, "tiers": tiers, "drops": drops, "farming": farming, "near": near}


def credit_flag_sql(flag):
    return {"default": "c.defaulted > 0", "thin": "c.thin = 1", "frozen": "c.frozen = 1", "adjusted": "c.adjust != 0",
            "override": "c.limit_override IS NOT NULL", "nearlimit": "c.utilisation >= 0.9",
            "held": "u.held = 1",
            "overdue": "EXISTS (SELECT 1 FROM loans l WHERE l.borrower_id = u.id AND l.status = 'active' "
                       "AND l.due_at <= datetime('now', 'localtime'))"}.get(flag)


@app.get("/admin/credit")
@admin_required
def admin_credit():
    return render_admin_credit()


def render_admin_credit(preview=None, form=None):
    db = get_db()
    refresh_credit(db)
    data = admin_credit_data(db)
    flag = request.args.get("flag", "")
    flag = flag if flag in CREDIT_FLAGS else ""
    tier = request.args.get("tier", "")
    sort = request.args.get("sort", "low")
    sort = sort if sort in CREDIT_ADMIN_SORTS else "low"
    lo, hi = _int_arg("min", credit.MIN_SCORE, credit.MAX_SCORE), _int_arg("max", credit.MIN_SCORE, credit.MAX_SCORE)
    q = request.args.get("q", "").strip()
    where, args = [], []
    if q:
        where.append("LOWER(u.username) LIKE ?")
        args.append(f"%{q.lower()}%")
    if tier in data["tiers"]:
        where.append("c.tier = ?")
        args.append(tier)
    if lo is not None:
        where.append("c.score >= ?")
        args.append(lo)
    if hi is not None:
        where.append("c.score <= ?")
        args.append(hi)
    if credit_flag_sql(flag):
        where.append(credit_flag_sql(flag))
    frm = "FROM user_credit c JOIN users u ON u.id = c.user_id" + (" WHERE " + " AND ".join(where) if where else "")
    total = db.execute(f"SELECT COUNT(*) {frm}", args).fetchone()[0]
    pages = max(1, -(-total // CREDIT_PAGE))
    try:
        page = min(pages, max(1, int(request.args.get("page", 1))))
    except ValueError:
        page = 1
    rows = db.execute(
        "SELECT u.id, u.username, u.held, c.score, c.tier, c.multiplier, c.thin, c.utilisation, c.ontime, c.late, "
        "c.defaulted, c.adjust, c.frozen, c.limit_override, c.updated_at, "
        "(SELECT COALESCE(SUM(owed), 0) FROM loans l WHERE l.borrower_id = u.id AND l.status = 'active') AS owed "
        f"{frm} ORDER BY {CREDIT_ADMIN_SORTS[sort]} LIMIT ? OFFSET ?", args + [CREDIT_PAGE, (page - 1) * CREDIT_PAGE]).fetchall()
    return render_template("admin_credit.html", rows=rows, total=total, page=page, pages=pages, flags=CREDIT_FLAGS,
                           view={"flag": flag, "tier": tier, "sort": sort, "min": lo, "max": hi, "q": q},
                           preview=preview, form=form, FACTOR_LABELS=credit.FACTOR_LABELS, **data)


@app.post("/admin/credit/recompute")
@admin_required
def admin_credit_recompute():
    done = recompute_all_credit(get_db(), reason="admin recompute")
    log_audit("credit.recompute", "site", 0, "Credit scores", f"{len(done)} players re-scored")
    flash(f"Re-scored {len(done)} players.", "success")
    return back(url_for("admin_credit"))


@app.post("/admin/credit/config")
@admin_required
def admin_credit_config():
    """Owner only. `action` is 'preview' (recompute everyone in memory and show the tier counts before and after) or
    'save' (store the settings and re-score everyone) or 'reset' (back to the defaults)."""
    if not is_owner():
        flash("Only the owner can change the scoring model.", "error")
        return back(url_for("admin_credit"))
    db = get_db()
    action = request.form.get("action", "")
    base = credit_config(db)
    try:
        if action == "reset":
            set_setting(db, "credit_cfg", "")
            done = recompute_all_credit(db, reason="model reset")
            log_audit("credit.config", "site", 0, "Credit scores", f"Reset to the defaults; {len(done)} players re-scored")
            flash("Scoring model reset to the defaults.", "success")
            return redirect(url_for("admin_credit"))
        cfg = credit_form_config(request.form, base)
        if action == "save":
            overrides = {k: cfg[k] for k in ("weights", "tiers", "multiplier", "default_cap", "overdue_cap",
                                             "held_cap", "half_life")}
            set_setting(db, "credit_cfg", json.dumps(overrides))
            done = recompute_all_credit(db, reason="model changed")
            log_audit("credit.config", "site", 0, "Credit scores",
                      f"Weights {', '.join(f'{k} {v * 100:.0f}%' for k, v in cfg['weights'].items())}; "
                      f"{len(done)} players re-scored")
            flash(f"Scoring model saved and {len(done)} players re-scored.", "success")
            return redirect(url_for("admin_credit"))
        after = recompute_all_credit(db, cfg, dry=True)
        before = [(r["score"], r["tier"]) for r in db.execute("SELECT score, tier FROM user_credit")]
        preview = {"before": _tier_counts(before, base), "after": _tier_counts(after.values(), cfg),
                   "moved": sum(1 for r in db.execute("SELECT user_id, score FROM user_credit")
                                if after.get(r["user_id"]) and after[r["user_id"]][0] != r["score"]),
                   "cfg": cfg}
        return render_admin_credit(preview=preview, form=request.form)
    except TradeError as e:
        flash(str(e), "error")
        return back(url_for("admin_credit"))


def _credit_target(uid, action):
    """The user row an admin may change credit settings on, or None (after flashing why)."""
    db = get_db()
    u, error = user_action_error(db, uid, action)
    if u is None:
        abort(404)
    if error is None and u["is_admin"]:
        error = "Admins aren't scored."
    if error:
        flash(error, "error")
        return None
    return u


def _credit_done(uid):
    return back(url_for("admin_user", uid=uid) + "#credit")


@app.post("/admin/users/<int:uid>/credit/adjust")
@admin_required
def admin_credit_adjust(uid):
    u = _credit_target(uid, "credit")
    if u is None:
        return _credit_done(uid)
    db = get_db()
    try:
        points = int(request.form.get("points", ""))
    except ValueError:
        flash("Enter the points as a whole number (0 clears an adjustment).", "error")
        return _credit_done(uid)
    cap = credit_config(db)["max_adjust"]
    reason = request.form.get("reason", "").strip()[:200]
    if abs(points) > cap:
        flash(f"An adjustment can be at most ±{cap} points.", "error")
    elif points and not reason:
        flash("Say why: a reason is required for an adjustment.", "error")
    else:
        get_credit(db, uid, max_age=60)
        db.execute("UPDATE user_credit SET adjust = ?, adjust_reason = ?, reviewed_by = ?, reviewed_at = ? "
                   "WHERE user_id = ?", (points, reason if points else "", g.user["username"], now_str(), uid))
        apply_credit(db, uid, "admin adjustment")
        log_audit("credit.adjust", "user", uid, u["username"], f"{points:+d} points" + (f": {reason}" if points else " (cleared)"))
        flash("Adjustment cleared." if not points else f"Credit score adjusted by {points:+d}.", "success")
    return _credit_done(uid)


@app.post("/admin/users/<int:uid>/credit/freeze")
@admin_required
def admin_credit_freeze(uid):
    u = _credit_target(uid, "credit")
    if u is None:
        return _credit_done(uid)
    db = get_db()
    freeze = request.form.get("freeze") == "1"
    if get_credit(db, uid, max_age=60) is None:
        flash("This account has no score.", "error")
        return _credit_done(uid)
    db.execute("UPDATE user_credit SET frozen = ?, reviewed_by = ?, reviewed_at = ? WHERE user_id = ?",
               (int(freeze), g.user["username"], now_str(), uid))
    log_audit("credit.freeze" if freeze else "credit.unfreeze", "user", uid, u["username"],
              request.form.get("reason", "").strip()[:200])
    if freeze:
        log_event("credit_frozen", user_id=uid, username=u["username"], detail=f"by {g.user['username']}")
    flash(f"{u['username']} can't borrow until you unfreeze them." if freeze else f"{u['username']} can borrow again.",
          "success")
    return _credit_done(uid)


@app.post("/admin/users/<int:uid>/credit/limit")
@admin_required
def admin_credit_limit(uid):
    u = _credit_target(uid, "credit")
    if u is None:
        return _credit_done(uid)
    db = get_db()
    raw = request.form.get("limit", "").strip()
    try:
        value = float(raw) if raw else None
        if value is not None and not 0 <= value <= 1_000_000:
            raise ValueError
    except ValueError:
        flash("Enter a limit between 0 and 1,000,000, or leave it blank to use the score.", "error")
        return _credit_done(uid)
    get_credit(db, uid, max_age=60)
    db.execute("UPDATE user_credit SET limit_override = ?, reviewed_by = ?, reviewed_at = ? WHERE user_id = ?",
               (value, g.user["username"], now_str(), uid))
    log_audit("credit.limit", "user", uid, u["username"], f"Ⓜ{value:,.2f}" if value is not None else "cleared")
    flash(f"Borrowing limit fixed at Ⓜ{value:,.2f}." if value is not None else "Borrowing limit follows the score again.",
          "success")
    return _credit_done(uid)


@app.get("/admin/log")
@admin_required
def admin_log():
    db = get_db()
    q = request.args.get("q", "").strip()
    try:
        page = max(1, int(request.args.get("page", 1)))
    except ValueError:
        page = 1
    where, args = "", []
    if q:
        like = f"%{q.lower()}%"
        where = ("WHERE LOWER(actor_name) LIKE ? OR LOWER(action) LIKE ? OR LOWER(target_label) LIKE ? "
                 "OR LOWER(detail) LIKE ?")
        args = [like] * 4
        # also match the readable label ("Banned a user from trading") by finding keys whose label matches
        keys = [k for k, label in AUDIT_ACTIONS.items() if q.lower() in label.lower()]
        if keys:
            where += f" OR action IN ({','.join('?' * len(keys))})"
            args += keys
    total = db.execute(f"SELECT COUNT(*) FROM audit_log {where}", args).fetchone()[0]
    pages = max(1, -(-total // AUDIT_PAGE))
    page = min(page, pages)
    rows = db.execute(f"SELECT a.*, (m.id IS NOT NULL) AS market_exists FROM audit_log a "
                      "LEFT JOIN markets m ON a.target_type = 'market' AND m.id = CAST(a.target_id AS INTEGER) "
                      f"{where} ORDER BY a.id DESC LIMIT ? OFFSET ?", args + [AUDIT_PAGE, (page - 1) * AUDIT_PAGE]).fetchall()
    return render_template("admin_log.html", rows=rows, q=q, page=page, pages=pages, total=total,
                           labels=AUDIT_ACTIONS)


@app.post("/admin/users/<int:uid>/reset-password")
@admin_required
def admin_reset_password(uid):
    db = get_db()
    u = db.execute("SELECT id, username FROM users WHERE id = ?", (uid,)).fetchone()
    if u is None:
        abort(404)
    if not can_manage(uid):
        flash(NOT_ALLOWED, "error")
    else:
        pw = set_temporary_password(db, uid)
        log_audit("user.password_reset", "user", uid, u["username"])
        flash(f"Temporary password for {u['username']}: {pw}. Share it privately; they can change it on their "
              "Portfolio page.", "notice")
    return back(url_for("admin") + "#users")


# ---------------------------------------------------------------- admin: alts, risk, bulk actions

def set_setting(db, key, value):
    if value:
        db.execute("INSERT INTO site_settings (key, value, updated_at) VALUES (?, ?, ?) "
                   "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
                   (key, value, now_str()))
    else:
        db.execute("DELETE FROM site_settings WHERE key = ?", (key,))
    _clear_settings_cache()


def decode_risk(row):
    """A user_risk row with its JSON columns opened up (reasons as (points, kind, text), links as {id: info})."""
    if row is None:
        return None
    d = dict(row)
    d["reasons"] = [tuple(x) for x in json.loads(row["reasons"] or "[]")]
    d["links"] = {int(k): v for k, v in json.loads(row["links"] or "{}").items()}
    return d


def user_identity(db, u):
    """Everything an admin sees on a user's page under 'Identity & risk': email, devices, IPs, history, risk."""
    uid = u["id"]
    pending = db.execute("SELECT email FROM login_challenges WHERE username = ? COLLATE NOCASE", (u["username"],)).fetchone()
    email = u["email"] if u["email_verified"] else (pending["email"] if pending else u["email"])
    cls = security.email_provider_class(security.normalize_email(email)[1], *domain_lists(db)) if email and \
        security.normalize_email(email)[1] else ("normal", 0, "")
    events = []
    for e in db.execute("SELECT * FROM login_events WHERE user_id = ? ORDER BY id DESC LIMIT 50", (uid,)):
        try:
            meta = json.loads(e["fp_json"] or "{}")
        except ValueError:
            meta = {}
        events.append(dict(e, agent=security.parse_ua(e["ua"]), meta=meta))

    def shared(kind, value):
        return db.execute("SELECT DISTINCT user_id, username FROM sightings WHERE kind = ? AND value = ? AND user_id != ?",
                          (kind, value, uid)).fetchall()
    sightings = {}
    for kind in ("ip", "net", "device", "fp", "fp_parts"):
        rows = []
        for r in db.execute("SELECT * FROM sightings WHERE user_id = ? AND kind = ? ORDER BY last_seen DESC LIMIT 30",
                            (uid, kind)):
            others = shared(kind, r["value"])
            live = {x["id"] for x in db.execute(f"SELECT id FROM users WHERE id IN ({','.join('?' * len(others)) or 'NULL'})",
                                                [o["user_id"] for o in others])}
            rows.append(dict(r, others=[(o["username"], o["user_id"] in live, o["user_id"]) for o in others]))
        sightings[kind] = rows
    signup = next((e for e in reversed(events) if e["event"] == "signup"), None)
    log_rows = db.execute("SELECT * FROM security_events WHERE user_id = ? ORDER BY id DESC LIMIT 40", (uid,)).fetchall()
    return {"email": email, "email_verified": bool(u["email_verified"]), "provider": cls, "events": events,
            "log": log_rows,
            "sightings": sightings, "signup": signup, "risk": decode_risk(
                db.execute("SELECT * FROM user_risk WHERE user_id = ?", (uid,)).fetchone())}


@app.post("/admin/users/<int:uid>/risk")
@admin_required
def admin_risk(uid):
    db = get_db()
    action = request.form.get("action", "")
    if action not in ("approve", "hold", "rescan"):
        abort(400)
    u, error = user_action_error(db, uid, action)
    if u is None:
        abort(404)
    if error:
        flash(error, "error")
    elif action == "rescan":
        apply_risk(db, uid)
        flash(f"Re-scanned {u['username']}.", "success")
    elif action == "approve":
        set_risk_status(db, uid, "approved")
        log_audit("user.approve", "user", uid, u["username"])
        flash(f"Approved {u['username']}. They can use the site normally.", "success")
    else:
        set_risk_status(db, uid, "held")
        log_audit("user.hold", "user", uid, u["username"])
        flash(f"{u['username']} is on hold: they can look around but not bet, lend, comment or propose.", "success")
    return back(url_for("admin_user", uid=uid))


BULK_ACTIONS = {"delete": "Delete", "ban": "Ban from trading", "allow": "Allow trading", "mute": "Mute",
                "unmute": "Unmute", "hold": "Hold for review", "approve": "Approve", "rescan": "Re-scan"}
BULK_MAX = 200


@app.post("/admin/users/bulk")
@admin_required
def admin_users_bulk():
    """Apply one action to many accounts. Each account goes through the same checks as its own page
    (user_action_error), is handled on its own, and gets its own Admin log entry; refused ones are listed."""
    db = get_db()
    action = request.form.get("action", "")
    ids = []
    for raw in request.form.getlist("uids"):
        if raw.isdigit() and int(raw) not in ids:
            ids.append(int(raw))
    if action not in BULK_ACTIONS:
        flash("Pick an action.", "error")
    elif not ids:
        flash("Tick at least one account first.", "error")
    elif len(ids) > BULK_MAX:
        flash(f"Pick at most {BULK_MAX} accounts at a time.", "error")
    else:
        done, skipped = [], []
        pool = risk_pool(db) if action == "rescan" else None
        for uid in ids:
            u, error = user_action_error(db, uid, action)
            if error:
                skipped.append(f"{u['username'] if u else uid}: {error}")
                continue
            name = u["username"]
            try:
                if action == "delete":
                    amount = delete_account(db, uid)
                    log_audit("user.delete", "user", uid, name, f"Open bets reversed (Ⓜ{amount:,.2f}). (bulk)")
                elif action == "ban":
                    if db.execute("SELECT 1 FROM trade_bans WHERE user_id = ?", (uid,)).fetchone():
                        raise TradeError("already banned from trading")
                    refund = ban_user_from_trading(db, uid)
                    log_audit("user.ban", "user", uid, name, f"Refunded Ⓜ{refund:,.2f} from open bets. (bulk)")
                elif action == "allow":
                    if not db.execute("DELETE FROM trade_bans WHERE user_id = ?", (uid,)).rowcount:
                        raise TradeError("wasn't banned")
                    log_audit("user.unban", "user", uid, name, "(bulk)")
                elif action == "mute":
                    if db.execute("SELECT 1 FROM comment_mutes WHERE user_id = ?", (uid,)).fetchone():
                        raise TradeError("already muted")
                    db.execute("INSERT INTO comment_mutes (user_id, created_at) VALUES (?, ?)", (uid, now_str()))
                    log_audit("user.comment_mute", "user", uid, name, "(bulk)")
                elif action == "unmute":
                    if not db.execute("DELETE FROM comment_mutes WHERE user_id = ?", (uid,)).rowcount:
                        raise TradeError("wasn't muted")
                    log_audit("user.comment_unmute", "user", uid, name, "(bulk)")
                elif action == "hold":
                    set_risk_status(db, uid, "held")
                    log_audit("user.hold", "user", uid, name, "(bulk)")
                elif action == "approve":
                    set_risk_status(db, uid, "approved")
                    log_audit("user.approve", "user", uid, name, "(bulk)")
                else:
                    apply_risk(db, uid, pool)
            except TradeError as e:
                skipped.append(f"{name}: {e}")
                continue
            done.append(name)
        if done:
            log_audit("user.bulk", "user", "", f"{len(done)} account(s)",
                      f"{BULK_ACTIONS[action]}: {', '.join(done)[:380]}")
        msg = f"{BULK_ACTIONS[action]}: {len(done)} done" + (f", {len(skipped)} skipped" if skipped else "") + "."
        if skipped:
            msg += " Skipped: " + "; ".join(skipped)[:300]
        flash(msg, "success" if done else "error")
    return back(url_for("admin") + "#users")


EVENT_PAGE = 50


@app.get("/admin/events")
@admin_required
def admin_events():
    """The event log: sign-ups, log-ins, failures, emails, holds, errors and admin actions, newest first. Events about
    admins and the owner are only shown to the owner (their IPs and devices are private like everyone else's are
    to non-admins)."""
    db = get_db()
    sev = request.args.get("severity", "")
    kind = request.args.get("kind", "")
    q = request.args.get("q", "").strip()
    try:
        page = max(1, int(request.args.get("page", 1)))
    except ValueError:
        page = 1
    where, args = [], []
    if not is_owner():
        where.append("(e.user_id IS NULL OR u.id IS NULL OR (u.is_admin = 0 AND u.id != ?))")
        args.append(g.owner_id or -1)
    if sev in eventlog.SEVERITIES:
        where.append("e.severity = ?")
        args.append(sev)
    if kind in eventlog.EVENTS:
        where.append("e.kind = ?")
        args.append(kind)
    if q:
        like = f"%{q.lower()}%"
        where.append("(LOWER(e.username) LIKE ? OR e.ip LIKE ? OR LOWER(e.detail) LIKE ? OR e.request_id = ? "
                     "OR LOWER(e.path) LIKE ?)")
        args += [like, f"{q}%", like, q, like]
    clause = ("WHERE " + " AND ".join(where)) if where else ""
    frm = f"FROM security_events e LEFT JOIN users u ON u.id = e.user_id {clause}"
    total = db.execute(f"SELECT COUNT(*) {frm}", args).fetchone()[0]
    pages = max(1, -(-total // EVENT_PAGE))
    page = min(page, pages)
    rows = db.execute(f"SELECT e.* {frm} ORDER BY e.id DESC LIMIT ? OFFSET ?", args + [EVENT_PAGE, (page - 1) * EVENT_PAGE]).fetchall()
    day = time.time() - 86400
    summary = {r["severity"]: r["n"] for r in db.execute(
        "SELECT severity, COUNT(*) AS n FROM security_events WHERE created_at >= ? GROUP BY severity", (day,))}
    return render_template("admin_events.html", rows=rows, q=q, sev=sev, kind=kind, page=page, pages=pages, total=total,
                           catalog=eventlog.EVENTS, summary=summary)


def risk_clusters(db):
    """Groups of accounts tied together by shared devices, IPs, emails or loans (union-find over the saved links)."""
    parent = {}

    def find(x):
        parent.setdefault(x, x)
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x
    rows = {r["user_id"]: r for r in db.execute(
        "SELECT r.*, u.username FROM user_risk r JOIN users u ON u.id = r.user_id WHERE u.is_admin = 0")}
    for uid, r in rows.items():
        for other in json.loads(r["links"] or "{}"):
            find(uid)
            parent[find(int(other))] = find(uid)
    groups = {}
    for uid in rows:
        if uid in parent:
            groups.setdefault(find(uid), []).append(uid)
    out = []
    for members in groups.values():
        members = [m for m in members if m in rows]
        if len(members) >= 2 and any(rows[m]["status"] in ("held", "flagged") for m in members):
            out.append({"accounts": [{"id": m, "username": rows[m]["username"], "status": rows[m]["status"],
                                      "score": rows[m]["score"]} for m in sorted(members, key=lambda m: -rows[m]["score"])],
                        "top": max(rows[m]["score"] for m in members)})
    return sorted(out, key=lambda c: -c["top"])[:30]


@app.get("/admin/security")
@admin_required
def admin_security():
    db = get_db()
    queue = []
    for r in db.execute("SELECT r.*, u.username, u.created_at, u.email, u.email_verified, u.balance FROM user_risk r "
                        "JOIN users u ON u.id = r.user_id WHERE r.status IN ('held', 'flagged') AND u.is_admin = 0 "
                        "AND u.id != ? ORDER BY (r.status = 'held') DESC, r.score DESC LIMIT 200", (g.owner_id or -1,)):
        d = decode_risk(r)
        d.update(username=r["username"], created_at=r["created_at"], balance=r["balance"])
        queue.append(d)
    blocked_emails = db.execute("SELECT * FROM email_ledger WHERE status = 'deleted' ORDER BY created_at DESC LIMIT 200").fetchall()
    return render_template(
        "admin_security.html", queue=queue, clusters=risk_clusters(db), blocked_emails=blocked_emails,
        blocked_text="\n".join(security.parse_domain_list(get_setting(db, "email_blocked"))),
        shady_text="\n".join(security.parse_domain_list(get_setting(db, "email_shady"))),
        networks_text="\n".join(security.parse_network_list(get_setting(db, "common_networks"))),
        bundled_blocked=len(security.bundled_lists()[0]), bundled_shady=len(security.bundled_lists()[1]),
        school=sorted(security.school_domains()), thresholds={"hold": security.HOLD_THRESHOLD,
                                                              "flag": security.FLAG_THRESHOLD,
                                                              "days": security.NEW_ACCOUNT_DAYS,
                                                              "common": security.COMMON_THRESHOLD},
        bulk_actions=BULK_ACTIONS)


@app.post("/admin/security/lists")
@admin_required
def admin_security_lists():
    db = get_db()
    set_setting(db, "email_blocked", "\n".join(security.parse_domain_list(request.form.get("blocked", ""))))
    set_setting(db, "email_shady", "\n".join(security.parse_domain_list(request.form.get("shady", ""))))
    set_setting(db, "common_networks", "\n".join(security.parse_network_list(request.form.get("networks", ""))))
    log_audit("security.lists", "site", "security", "Security lists")
    flash("Saved. Re-scan to apply the new lists to existing accounts.", "success")
    return redirect(url_for("admin_security") + "#lists")


@app.post("/admin/security/rescan")
@admin_required
def admin_security_rescan():
    db = get_db()
    pool, cfg = risk_pool(db), risk_config(db)
    ids = [r["id"] for r in db.execute("SELECT id FROM users WHERE is_admin = 0 AND id != ?", (g.owner_id or -1,))]
    held = flagged = 0
    for uid in ids:
        status = apply_risk(db, uid, pool, cfg)
        held += status == "held"
        flagged += status == "flagged"
    log_audit("security.rescan", "site", "security", "All accounts", f"{len(ids)} scanned: {held} held, {flagged} flagged")
    flash(f"Scanned {len(ids)} accounts: {held} held, {flagged} flagged.", "success")
    return redirect(url_for("admin_security"))


@app.post("/admin/security/release-email")
@admin_required
def admin_release_email():
    db = get_db()
    canon = request.form.get("canonical", "")
    if db.execute("UPDATE email_ledger SET status = 'released', released_by = ?, released_at = ? "
                  "WHERE canonical = ? AND status = 'deleted'", (g.user["username"], time.time(), canon)).rowcount:
        log_audit("email.release", "site", "email", canon)
        flash(f"{canon} can be used to sign up again.", "success")
    else:
        flash("That email isn't blocked.", "error")
    return redirect(url_for("admin_security") + "#emails")


# ---------------------------------------------------------------- brackets
# Admins create a single-elimination bracket (any 2-64 teams; top seeds get byes). Each player fills in one bracket
# before it locks. When an admin enters a game's winner, everyone who picked it is paid pick_reward right away;
# when the final is entered, the three best brackets (most correct picks, then most points, where later rounds count
# more, then whoever entered first) get prize1, prize2 and prize3. The optional entry fee goes to the lottery pot.

BRACKET_MAX_AMOUNT = 100000


def bracket_games(br):
    return brackets.build_games(len(json.loads(br["teams"])))


def bracket_results(br):
    return brackets.parse_winners(json.loads(br["results"] or "{}"))


def bracket_locked(br):
    """No more entries or changes: the lock time passed, a result is in, or it's over."""
    return (br["status"] != "open" or datetime.now() >= parse_dt(br["locks_at"])
            or bool(bracket_results(br)))


def _bracket_money(db, user_id, amount, br, detail):
    """Pay (or, negative, charge) a player inside the caller's transaction, with an activity row."""
    amount = cents(amount)
    if abs(amount) < 0.01:
        return 0.0
    db.execute("UPDATE users SET balance = ROUND(balance + ?, 2) WHERE id = ?", (amount, user_id))
    log_activity(db, user_id, "bracket", amount, None, f"{br['title']}: {detail}")
    return amount


def _parse_amount(name, default="0"):
    raw = (request.form.get(name, default) or "0").strip().replace(",", "")
    value = float(raw)
    if not math.isfinite(value) or value < 0 or value > BRACKET_MAX_AMOUNT:
        raise ValueError
    return cents(value)


def create_bracket(db, user_id, title, description, teams, locks_at, entry_fee, pick_reward, prizes):
    title, description = title.strip(), description.strip()
    if not 3 <= len(title) <= 120:
        raise TradeError("Give the bracket a title (3-120 characters).")
    if len(description) > 1000:
        raise TradeError("Keep the description under 1,000 characters.")
    teams = [t.strip() for t in teams if t.strip()]
    if not brackets.MIN_TEAMS <= len(teams) <= brackets.MAX_TEAMS:
        raise TradeError(f"List between {brackets.MIN_TEAMS} and {brackets.MAX_TEAMS} teams, one per line.")
    if any(len(t) > 40 for t in teams):
        raise TradeError("Team names can be at most 40 characters.")
    if len({t.lower() for t in teams}) != len(teams):
        raise TradeError("Each team can only be listed once.")
    if locks_at <= datetime.now():
        raise TradeError("Picks have to lock in the future.")
    p1, p2, p3 = prizes
    if not p1 >= p2 >= p3:
        raise TradeError("Prizes go up from 3rd to 1st place: 1st ≥ 2nd ≥ 3rd.")
    cur = db.execute(
        "INSERT INTO brackets (title, description, teams, entry_fee, pick_reward, prize1, prize2, prize3, locks_at, "
        "created_by, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (title, description, json.dumps(teams), entry_fee, pick_reward, p1, p2, p3,
         locks_at.strftime("%Y-%m-%d %H:%M:%S"), user_id, now_str()))
    return cur.lastrowid


def save_bracket_picks(db, user_id, bracket_id, picks):
    """Create or update the player's bracket. The entry fee (if any) is charged the first time."""
    db.execute("BEGIN IMMEDIATE")
    try:
        br = db.execute("SELECT * FROM brackets WHERE id = ?", (bracket_id,)).fetchone()
        if br is None:
            raise TradeError("That bracket doesn't exist.")
        if bracket_locked(br):
            raise TradeError("Picks for this bracket are locked.")
        if db.execute("SELECT 1 FROM trade_bans WHERE user_id = ?", (user_id,)).fetchone():
            raise TradeError("An admin has turned off betting for your account.")
        block = overdue_block(db, user_id)
        if block:
            raise TradeError(block)
        games = bracket_games(br)
        clean = brackets.clean_picks(games, picks)
        if not clean:
            raise TradeError("Pick at least one winner.")
        now = now_str()
        entry = db.execute("SELECT * FROM bracket_entries WHERE bracket_id = ? AND user_id = ?",
                           (bracket_id, user_id)).fetchone()
        if entry is None:
            fee = cents(br["entry_fee"])
            if fee > 0:
                bal = db.execute("SELECT balance FROM users WHERE id = ?", (user_id,)).fetchone()["balance"]
                if bal + EPS < fee:
                    raise TradeError(f"The entry fee is Ⓜ{fee:,.2f} but you have Ⓜ{bal:,.2f}.")
                _bracket_money(db, user_id, -fee, br, "entry fee")
                add_to_lottery_pot(db, fee, "fee")
            db.execute("INSERT INTO bracket_entries (bracket_id, user_id, picks, fee_paid, created_at, updated_at) "
                       "VALUES (?, ?, ?, ?, ?, ?)", (bracket_id, user_id, json.dumps(clean), fee, now, now))
        else:
            db.execute("UPDATE bracket_entries SET picks = ?, updated_at = ? WHERE id = ?",
                       (json.dumps(clean), now, entry["id"]))
        db.execute("COMMIT")
    except Exception:
        db.execute("ROLLBACK")
        raise
    return len(clean), len(brackets.playable(games))


def _rescore_entries(db, br, games, results):
    for e in db.execute("SELECT id, picks FROM bracket_entries WHERE bracket_id = ?", (br["id"],)).fetchall():
        correct, points = brackets.score(games, brackets.parse_winners(json.loads(e["picks"])), results)
        db.execute("UPDATE bracket_entries SET correct = ?, points = ? WHERE id = ?", (correct, points, e["id"]))


def set_bracket_result(db, bracket_id, gid, team, resolver=None):
    """Record game gid's winner, pay everyone who picked it, and finish the bracket after the final.
    Returns (number of correct pickers, whether the bracket just finished)."""
    db.execute("BEGIN IMMEDIATE")
    try:
        br = db.execute("SELECT * FROM brackets WHERE id = ?", (bracket_id,)).fetchone()
        if br is None or br["status"] != "open":
            raise TradeError("Results can only be entered on a running bracket.")
        games, results = bracket_games(br), bracket_results(br)
        if gid not in brackets.ready_games(games, results):
            raise TradeError("That game can't be settled yet (or already has a result).")
        if team not in brackets.participants(games, gid, results):
            raise TradeError("Pick one of the two teams in that game.")
        results[gid] = team
        db.execute("UPDATE brackets SET results = ? WHERE id = ?", (json.dumps(results), bracket_id))
        teams = json.loads(br["teams"])
        n_rounds = brackets.round_count(len(teams))
        what = f"{brackets.round_name(games[gid]['round'], n_rounds)}: picked {teams[team]}"
        winners = 0
        for e in db.execute("SELECT id, user_id, picks FROM bracket_entries WHERE bracket_id = ?", (bracket_id,)).fetchall():
            if brackets.parse_winners(json.loads(e["picks"])).get(gid) == team:
                winners += 1
                paid = _bracket_money(db, e["user_id"], br["pick_reward"], br, f"{what} correctly")
                db.execute("UPDATE bracket_entries SET earned = ROUND(earned + ?, 2) WHERE id = ?", (paid, e["id"]))
        _rescore_entries(db, br, games, results)
        finished = gid == brackets.final_id(games)
        if finished:
            _award_bracket_prizes(db, br)
        db.execute("COMMIT")
    except Exception:
        db.execute("ROLLBACK")
        raise
    _settle_bracket_market(db, bracket_id, gid, team, resolver)
    ensure_bracket_markets(db, bracket_id)
    return winners, finished


def bracket_standings(db, bracket_id):
    return db.execute(
        "SELECT e.*, u.username FROM bracket_entries e JOIN users u ON u.id = e.user_id WHERE e.bracket_id = ? "
        "ORDER BY e.correct DESC, e.points DESC, e.created_at, e.id", (bracket_id,)).fetchall()


def _award_bracket_prizes(db, br):
    prizes = [br["prize1"], br["prize2"], br["prize3"]]
    for place, e in enumerate(bracket_standings(db, br["id"])[:3], start=1):
        paid = _bracket_money(db, e["user_id"], prizes[place - 1], br, f"finished #{place}")
        db.execute("UPDATE bracket_entries SET place = ?, prize = ? WHERE id = ?", (place, paid, e["id"]))
    db.execute("UPDATE brackets SET status = 'finished', finished_at = ? WHERE id = ?", (now_str(), br["id"]))


def undo_bracket_result(db, bracket_id, gid):
    """Take back a mistaken result (while the next game has none): the rewards it paid are taken back."""
    db.execute("BEGIN IMMEDIATE")
    try:
        br = db.execute("SELECT * FROM brackets WHERE id = ?", (bracket_id,)).fetchone()
        if br is None or br["status"] != "open":
            raise TradeError("Only results on a running bracket can be undone.")
        games, results = bracket_games(br), bracket_results(br)
        if not brackets.undoable(games, results, gid):
            raise TradeError("Undo the later game's result first.")
        mk = bracket_markets(db, bracket_id).get(gid)
        if mk is not None and mk["status"] == "resolved":
            raise TradeError("This game's “who wins” market has already paid out, so its result can't be taken back.")
        nxt = brackets.next_game(games, gid)
        team = results.pop(gid)
        db.execute("UPDATE brackets SET results = ? WHERE id = ?", (json.dumps(results), bracket_id))
        for e in db.execute("SELECT id, user_id, picks, earned FROM bracket_entries WHERE bracket_id = ?",
                            (bracket_id,)).fetchall():
            if brackets.parse_winners(json.loads(e["picks"])).get(gid) == team and br["pick_reward"] > 0:
                back = min(cents(br["pick_reward"]), cents(e["earned"]))
                _bracket_money(db, e["user_id"], -back, br, "a result was corrected, its reward taken back")
                db.execute("UPDATE bracket_entries SET earned = ROUND(earned - ?, 2) WHERE id = ?", (back, e["id"]))
        _rescore_entries(db, br, games, results)
        db.execute("COMMIT")
    except Exception:
        db.execute("ROLLBACK")
        raise
    markets = bracket_markets(db, bracket_id)
    if mk is not None and mk["status"] == "open":  # take back the proposed result and reopen betting
        if mk["proposed_outcome_id"] is not None:
            retract_result(db, mk["id"])
        db.execute("UPDATE markets SET closes_at = ? WHERE id = ?", (_bracket_market_closes(), mk["id"]))
    # the next game's matchup is unknown again: its market is void
    if nxt is not None and nxt in markets and markets[nxt]["status"] == "open":
        cancel_market(db, markets[nxt]["id"])


def cancel_bracket(db, bracket_id):
    """Call off a bracket: entry fees are refunded; rewards already paid are kept."""
    db.execute("BEGIN IMMEDIATE")
    try:
        br = db.execute("SELECT * FROM brackets WHERE id = ?", (bracket_id,)).fetchone()
        if br is None or br["status"] != "open":
            raise TradeError("Only a running bracket can be cancelled.")
        for e in db.execute("SELECT id, user_id, fee_paid FROM bracket_entries WHERE bracket_id = ?",
                            (bracket_id,)).fetchall():
            _bracket_money(db, e["user_id"], e["fee_paid"], br, "bracket cancelled, entry fee refunded")
        db.execute("UPDATE brackets SET status = 'cancelled', finished_at = ? WHERE id = ?", (now_str(), bracket_id))
        db.execute("COMMIT")
    except Exception:
        db.execute("ROLLBACK")
        raise
    for mk in bracket_markets(db, bracket_id).values():
        if mk["status"] == "open":
            cancel_market(db, mk["id"])


# ---------------------------------------------------------------- bracket "who wins" markets & odds
# Every game whose two teams are known gets a market with the two teams as its outcomes (outcome 0 is the game's
# first team), opened automatically: first-round games when the bracket is made, later ones as results come in.
# It opens at the game's win chance (below), stays there until its first bet, and charges no entry fee.
# Entering the game's result closes it and
# pays it out at once, with no challenge window, so that result can't be undone afterwards. If a matchup stops
# being real (an earlier result was undone, or the bracket was cancelled) its market is cancelled and every bet
# refunded. Win chances on the bracket page blend the seeds with how many brackets picked each team to win the
# game (brackets.pick_prob).

BRACKET_MARKET_DAYS = 60  # betting stays open until the result is entered; this is only a backstop


def _bracket_market_closes():
    return (datetime.now() + timedelta(days=BRACKET_MARKET_DAYS)).strftime("%Y-%m-%d %H:%M:%S")


def bracket_markets(db, bracket_id):
    """{game id: market} for a bracket's match markets that weren't cancelled."""
    return {m["bracket_game"]: m for m in db.execute(
        "SELECT * FROM markets WHERE bracket_id = ? AND status != 'cancelled' ORDER BY id", (bracket_id,))}


def _bracket_market_shares(p, liq):
    """Outcome shares that price the first team at p (kept between 2% and 98%)."""
    p = min(max(p, 0.02), 0.98)
    return (round(liq * math.log(p / (1 - p)), 2) if p > 0.5 else 0.0,
            round(liq * math.log((1 - p) / p), 2) if p < 0.5 else 0.0)


def sync_bracket_market_prices(db, bracket_id):
    """Keep each untouched match market (no bets or limit orders yet) at the game's current win chance, which moves
    as brackets are filled in. Once someone bets, the market's own price takes over."""
    br = db.execute("SELECT * FROM brackets WHERE id = ?", (bracket_id,)).fetchone()
    if br is None or br["status"] != "open":
        return 0
    games, results = bracket_games(br), bracket_results(br)
    prob = bracket_prob_fn(db, br)
    moved = 0
    for gid, mk in bracket_markets(db, bracket_id).items():
        if mk["status"] != "open" or gid in results or db.execute(
                "SELECT 1 FROM trades WHERE market_id = ? UNION ALL SELECT 1 FROM limit_orders WHERE market_id = ? "
                "LIMIT 1", (mk["id"], mk["id"])).fetchone():
            continue
        a, b_team = brackets.participants(games, gid, results)
        outs = get_outcomes(db, mk["id"])
        if a is None or b_team is None or len(outs) != 2:
            continue
        want = _bracket_market_shares(prob(gid, a, b_team), mk["b"])
        if abs(outs[0]["shares"] - want[0]) < 0.01 and abs(outs[1]["shares"] - want[1]) < 0.01:
            continue
        db.execute("BEGIN IMMEDIATE")
        try:
            if db.execute("SELECT 1 FROM trades WHERE market_id = ? LIMIT 1", (mk["id"],)).fetchone() is None:
                db.execute("UPDATE outcomes SET shares = ? WHERE id = ?", (want[0], outs[0]["id"]))
                db.execute("UPDATE outcomes SET shares = ? WHERE id = ?", (want[1], outs[1]["id"]))
                snapshot_prices(db, mk["id"], mk["b"])
                moved += 1
            db.execute("COMMIT")
        except Exception:
            db.execute("ROLLBACK")
            raise
    return moved


def _insert_bracket_market(db, br, gid, a, b_team, games, prob):
    teams = json.loads(br["teams"])
    rnd = brackets.round_name(games[gid]["round"], brackets.round_count(len(teams)))
    an, bn = teams[a], teams[b_team]
    question = f"{an} vs {bn}: who wins? ({br['title']}, {rnd})"[:200]
    desc = f"Resolves to whichever of {an} or {bn} wins their {rnd} game in the “{br['title']}” bracket."
    src = "The result an admin enters on the bracket page."
    otherwise = ("Betting closes and the market pays out as soon as the result is entered. If the "
                 "bracket is cancelled, or an earlier result is taken back so this matchup no longer happens, the "
                 "market is cancelled and every bet is refunded.")
    liq = market_b(2)
    cur = db.execute(
        "INSERT INTO markets (question, description, category, b, closes_at, created_by, created_at, "
        "rules_source, rules_otherwise, bracket_id, bracket_game) VALUES (?, ?, 'Sports', ?, ?, NULL, ?, ?, ?, ?, ?)",
        (question, desc, liq, _bracket_market_closes(), now_str(), src, otherwise, br["id"], gid))
    mid = cur.lastrowid
    q0, q1 = _bracket_market_shares(prob(gid, a, b_team), liq)
    db.execute("INSERT INTO outcomes (market_id, label, shares, position) VALUES (?, ?, ?, 0)", (mid, an, q0))
    db.execute("INSERT INTO outcomes (market_id, label, shares, position) VALUES (?, ?, ?, 1)", (mid, bn, q1))
    snapshot_prices(db, mid, liq)
    return mid


def ensure_bracket_markets(db, bracket_id):
    """Open a market for every game of a running bracket whose two teams are known and that has none yet."""
    br = db.execute("SELECT * FROM brackets WHERE id = ?", (bracket_id,)).fetchone()
    if br is None or br["status"] != "open":
        return 0
    games, results = bracket_games(br), bracket_results(br)
    sync_bracket_market_prices(db, bracket_id)
    if all(gid in bracket_markets(db, bracket_id) for gid in brackets.ready_games(games, results)):
        return 0
    db.execute("BEGIN IMMEDIATE")
    try:
        made = 0
        have = bracket_markets(db, bracket_id)
        prob = bracket_prob_fn(db, br)
        for gid in brackets.ready_games(games, results):
            if gid not in have:
                a, b_team = brackets.participants(games, gid, results)
                _insert_bracket_market(db, br, gid, a, b_team, games, prob)
                made += 1
        db.execute("COMMIT")
    except Exception:
        db.execute("ROLLBACK")
        raise
    return made


def ensure_all_bracket_markets(db):
    for r in db.execute("SELECT id FROM brackets WHERE status = 'open'").fetchall():
        try:
            ensure_bracket_markets(db, r["id"])
        except sqlite3.Error:
            logging.exception("could not open bracket markets for bracket %s", r["id"])


def _settle_bracket_market(db, bracket_id, gid, team, resolver):
    """After a game's result: close its market and pay it out right away (no challenge window: the bracket result
    is the answer)."""
    mk = bracket_markets(db, bracket_id).get(gid)
    if mk is None or mk["status"] != "open":
        return
    br = db.execute("SELECT * FROM brackets WHERE id = ?", (bracket_id,)).fetchone()
    name = json.loads(br["teams"])[team]
    oid = next((o["id"] for o in get_outcomes(db, mk["id"]) if o["label"] == name), None)
    if oid is None:
        return
    db.execute("UPDATE markets SET closes_at = ? WHERE id = ?", (now_str(), mk["id"]))
    try:
        resolve_market(db, mk["id"], oid, resolver)
    except TradeError:
        logging.exception("could not resolve bracket market %s", mk["id"])


def bracket_prob_fn(db, br):
    """prob(gid, a, b) for brackets.advance_odds: the seed odds blended with how many brackets picked each team to
    win that game (brackets.pick_prob)."""
    counts = brackets.pick_counts([brackets.parse_winners(json.loads(r["picks"])) for r in db.execute(
        "SELECT picks FROM bracket_entries WHERE bracket_id = ?", (br["id"],))])

    def prob(gid, a, b):
        return brackets.pick_prob(counts, gid, a, b)
    return prob


_entry_odds_cache = {}


def bracket_entry_odds(br, games, results, standings, prob):
    """{entry id: {"first", "top3"}}: each bracket's chance of finishing 1st / in the top 3, by playing the rest out
    many times. Cached for two minutes per bracket state (it's the slowest thing on the page)."""
    if not standings:
        return {}
    by_entry = sorted(standings, key=lambda e: (e["created_at"], e["id"]))  # ties go to whoever entered first
    key = (DB_PATH, br["results"], tuple((e["id"], e["updated_at"]) for e in by_entry))
    hit = _entry_odds_cache.get(br["id"])
    if hit and hit[0] == key and time.time() - hit[1] < 120:
        return hit[2]
    undecided = len([x for x in brackets.playable(games) if x["id"] not in results])
    sims = max(200, min(2000, 1500000 // max(1, len(by_entry) * max(undecided, 1))))
    rng = random.Random(f"{br['id']}:{br['results']}")
    odds = brackets.entry_odds(games, results, [{"picks": brackets.parse_winners(json.loads(e["picks"]))}
                                                for e in by_entry], rng, sims, prob)
    out = {e["id"]: o for e, o in zip(by_entry, odds)}
    _entry_odds_cache[br["id"]] = (key, time.time(), out)
    return out


def bracket_analytics(db, br, standings):
    """What the bracket page shows around the bracket: each game's win chances and market, every team's chance of
    getting through each round, the stage it's at, the games up next, and each entered bracket's chances."""
    teams = json.loads(br["teams"])
    games, results = bracket_games(br), bracket_results(br)
    n_rounds = brackets.round_count(len(teams))
    prob = bracket_prob_fn(db, br)
    odds = brackets.advance_odds(games, results, prob)
    markets = bracket_markets(db, br["id"])
    out_teams = brackets.eliminated(games, results)
    game_odds = {}
    for x in brackets.playable(games):
        gid = x["id"]
        a, b_team = brackets.participants(games, gid, results)
        info = {"market": markets.get(gid)}
        if a is not None and b_team is not None:
            if gid in results:
                pa = 1.0 if results[gid] == a else 0.0
            else:
                pa = prob(gid, a, b_team)
            info.update(a=a, b=b_team, a_name=teams[a], b_name=teams[b_team], pa=pa, pb=1.0 - pa)
        game_odds[gid] = info
    round_of = {x["id"]: x["round"] for x in games}
    table = []
    for t, name in enumerate(teams):
        per = [0.0] * n_rounds
        for gid, d in odds.items():
            per[round_of[gid]] += d.get(t, 0.0)
        table.append({"team": t, "name": name, "seed": t + 1, "rounds": per, "champ": per[-1],
                      "alive": t not in out_teams})
    table.sort(key=lambda r: (-r["champ"], -sum(r["rounds"]), r["team"]))
    playable_ids = [x["id"] for x in brackets.playable(games)]
    pending = [gid for gid in playable_ids if gid not in results]
    final = brackets.final_id(games)
    if br["status"] == "cancelled":
        stage = "Cancelled"
    elif final in results:
        stage = "Finished"
    else:
        stage = brackets.round_name(min(games[gid]["round"] for gid in pending), n_rounds)
    upcoming = [dict(game_odds[gid], id=gid, round=brackets.round_name(games[gid]["round"], n_rounds))
                for gid in brackets.ready_games(games, results)]
    entry = {}
    if standings:
        eo = bracket_entry_odds(br, games, results, standings, prob) if bracket_locked(br) else {}
        for e in standings:
            picks = brackets.parse_winners(json.loads(e["picks"]))
            champ = picks.get(final)
            entry[e["id"]] = dict(eo.get(e["id"], {}), max=brackets.max_correct(games, picks, results),
                                  champ=teams[champ] if champ is not None else None,
                                  champ_alive=champ is not None and champ not in out_teams)
    # every game, round by round: its teams (or, before they're known, the likeliest ones) with their chances
    matchups = [{"name": brackets.round_name(r, n_rounds), "games": []} for r in range(n_rounds)]
    for x in brackets.playable(games):
        gid = x["id"]
        a, b_team = brackets.participants(games, gid, results)
        cands = sorted(odds[gid].items(), key=lambda kv: -kv[1])
        matchups[x["round"]]["games"].append({
            "id": gid, "known": a is not None and b_team is not None, "result": results.get(gid),
            "result_name": teams[results[gid]] if gid in results else None,
            "teams": [{"team": t, "name": teams[t], "seed": t + 1, "p": p} for t, p in cands[:4] if p > 0.0005],
            "market": markets.get(gid)})
    champ_picks = {}
    for e in standings or []:
        c = brackets.parse_winners(json.loads(e["picks"])).get(final)
        if c is not None:
            champ_picks[c] = champ_picks.get(c, 0) + 1
    popular = [{"name": teams[t], "seed": t + 1, "n": n, "share": n / max(1, len(standings)),
                "alive": t not in out_teams} for t, n in sorted(champ_picks.items(), key=lambda kv: (-kv[1], kv[0]))]
    # The projected bracket: real results where there are any; every other game is played out in order between the
    # two teams projected to meet there, and its projected winner is whichever of those two is favored head to
    # head. So each game's projection follows from the projections before it.
    pwin, prounds = {}, [{"name": brackets.round_name(r, n_rounds), "games": []} for r in range(n_rounds)]
    for x in games:
        gid = x["id"]
        if x["bye"] is not None:
            pwin[gid] = x["bye"]
            prounds[x["round"]]["games"].append({"id": gid, "bye": x["bye"], "bye_name": teams[x["bye"]]})
            continue
        if x["feed"] is None:
            pair, guessed = list(x["teams"]), [False, False]
        else:
            pair, guessed = [], []
            for f in x["feed"]:
                real = brackets.winner_of(games[f], results)
                pair.append(real if real is not None else pwin.get(f))
                guessed.append(real is None)
        a, b_team = pair
        result = results.get(gid)
        pa = (1.0 if result == a else 0.0) if result is not None else prob(gid, a, b_team)
        winner = result if result is not None else (a if pa >= 0.5 else b_team)
        pwin[gid] = winner
        prounds[x["round"]]["games"].append({
            "id": gid, "bye": None, "result": result, "winner": winner, "winner_name": teams[winner],
            "known": not any(guessed), "market": markets.get(gid),
            "slots": [{"team": t, "name": teams[t], "seed": t + 1, "projected": gs, "p": pv}
                      for t, gs, pv in ((a, guessed[0], pa), (b_team, guessed[1], 1.0 - pa))]})
    return {"games": game_odds, "teams": table, "win": odds, "h2h": prob, "projected": prounds,
            "projected_champion": teams[pwin[final]], "matchups": [m for m in matchups if m["games"]],
            "popular": popular,
            "round_names": [brackets.round_name(r, n_rounds) for r in range(n_rounds)],
            "stage": stage, "decided": len(results), "playable": len(playable_ids),
            "alive": len(teams) - len(out_teams), "upcoming": upcoming, "entry": entry,
            "champion": teams[results[final]] if final in results else None,
            "favorite": table[0] if table and table[0]["alive"] and final not in results else None}


def bracket_view(br, picks, results, show_picks=True):
    """Rounds of games for the template: each slot's team (as far as this bracket's picks say) and, once results
    are in, the real teams and winner."""
    teams = json.loads(br["teams"])
    games = bracket_games(br)
    n_rounds = brackets.round_count(len(teams))
    rounds = [{"name": brackets.round_name(r, n_rounds), "games": []} for r in range(n_rounds)]
    for g in games:
        mine = brackets.participants(games, g["id"], picks)
        real = brackets.participants(games, g["id"], results)
        slots = []
        for k in range(2):
            t = mine[k]
            slots.append({"team": t, "name": teams[t] if t is not None else None, "seed": t + 1 if t is not None else None,
                          "real": real[k], "real_name": teams[real[k]] if real[k] is not None else None})
        pick, result = picks.get(g["id"]), results.get(g["id"])
        rounds[g["round"]]["games"].append({
            "id": g["id"], "bye": g["bye"], "bye_name": teams[g["bye"]] if g["bye"] is not None else None,
            "slots": slots, "pick": pick if show_picks else None, "result": result,
            "pick_name": teams[pick] if pick is not None and show_picks else None,
            "result_name": teams[result] if result is not None else None,
            "hit": result is not None and pick == result if show_picks else None,
        })
    return rounds


def featured_bracket(db, user):
    """The bracket to show on the Markets page: one still open for picks (locking soonest), else one being played
    (newest). None when no bracket is running."""
    rows = db.execute("SELECT b.*, (SELECT COUNT(*) FROM bracket_entries e WHERE e.bracket_id = b.id) AS entries "
                      "FROM brackets b WHERE b.status = 'open' ORDER BY b.locks_at").fetchall()
    if not rows:
        return None
    open_rows = [r for r in rows if not bracket_locked(r)]
    br = open_rows[0] if open_rows else max(rows, key=lambda r: r["id"])
    entry = None
    if user:
        entry = db.execute("SELECT * FROM bracket_entries WHERE bracket_id = ? AND user_id = ?",
                           (br["id"], user["id"])).fetchone()
    games = bracket_games(br)
    return {"b": br, "locked": bracket_locked(br), "teams": len(json.loads(br["teams"])), "entry": entry,
            "decided": len(bracket_results(br)), "playable": len(brackets.playable(games)),
            "leader": (bracket_standings(db, br["id"]) or [None])[0] if bracket_locked(br) else None,
            "more": len(rows) - 1, "an": bracket_analytics(db, br, [])}


@app.get("/brackets")
def brackets_page():
    db = get_db()
    rows = db.execute("SELECT b.*, (SELECT COUNT(*) FROM bracket_entries e WHERE e.bracket_id = b.id) AS entries "
                      "FROM brackets b ORDER BY CASE b.status WHEN 'open' THEN 0 ELSE 1 END, b.locks_at DESC").fetchall()
    mine = set()
    if g.user:
        mine = {r[0] for r in db.execute("SELECT bracket_id FROM bracket_entries WHERE user_id = ?", (g.user["id"],))}
    items = []
    for r in rows:
        an = bracket_analytics(db, r, [])
        items.append({"b": r, "teams": len(json.loads(r["teams"])), "locked": bracket_locked(r),
                      "entered": r["id"] in mine, "fav": an["favorite"], "stage": an["stage"],
                      "champion": an["champion"]})
    return render_template("brackets.html", items=items,
                           locks_default=(datetime.now() + timedelta(days=3)).strftime("%Y-%m-%dT%H:%M"))


@app.post("/brackets")
@admin_required
def bracket_create():
    db = get_db()
    try:
        locks_at = datetime.fromisoformat(request.form.get("locks_at", ""))
        fee, reward = _parse_amount("entry_fee"), _parse_amount("pick_reward")
        prizes = (_parse_amount("prize1"), _parse_amount("prize2"), _parse_amount("prize3"))
    except ValueError:
        flash(f"Enter a lock time and amounts between 0 and {BRACKET_MAX_AMOUNT:,}.", "error")
        return redirect(url_for("brackets_page") + "#new")
    try:
        bid = create_bracket(db, g.user["id"], request.form.get("title", ""), request.form.get("description", ""),
                             request.form.get("teams", "").splitlines(), locks_at, fee, reward, prizes)
    except TradeError as e:
        flash(str(e), "error")
        return redirect(url_for("brackets_page") + "#new")
    ensure_bracket_markets(db, bid)
    br = db.execute("SELECT * FROM brackets WHERE id = ?", (bid,)).fetchone()
    log_audit("bracket.create", "bracket", bid, br["title"],
              f"{len(json.loads(br['teams']))} teams · Ⓜ{reward:,.2f}/pick · prizes Ⓜ{prizes[0]:,.2f}/"
              f"{prizes[1]:,.2f}/{prizes[2]:,.2f}")
    flash("Bracket created. Players can fill it in until it locks.", "success")
    return redirect(url_for("bracket_page", bid=bid))


@app.get("/brackets/<int:bid>")
def bracket_page(bid):
    db = get_db()
    br = db.execute("SELECT * FROM brackets WHERE id = ?", (bid,)).fetchone()
    if br is None:
        abort(404)
    locked, results = bracket_locked(br), bracket_results(br)
    games = bracket_games(br)
    mine = None
    if g.user:
        mine = db.execute("SELECT * FROM bracket_entries WHERE bracket_id = ? AND user_id = ?",
                          (bid, g.user["id"])).fetchone()
    standings = bracket_standings(db, bid)
    # whose bracket to show: your own, or (once picks are locked, so nobody can copy) anyone's from the standings
    viewing = mine
    try:
        want = int(request.args.get("entry", ""))
    except ValueError:
        want = None
    if want is not None and (locked or (mine and mine["id"] == want)):
        viewing = next((e for e in standings if e["id"] == want), viewing)
    picks = brackets.parse_winners(json.loads(viewing["picks"])) if viewing else {}
    can_pick = bool(g.user) and not locked and (viewing is None or viewing is mine)
    is_admin = bool(g.user and g.user["is_admin"])
    teams = json.loads(br["teams"])
    data = {"teams": teams, "games": [{"id": x["id"], "feed": x["feed"], "teams": x["teams"], "bye": x["bye"]}
                                      for x in games]}
    return render_template(
        "bracket.html", br=br, teams=teams, locked=locked, rounds=bracket_view(br, picks, results),
        mine=mine, viewing=viewing, viewing_name=next((e["username"] for e in standings if viewing and e["id"] == viewing["id"]), None),
        standings=standings, can_pick=can_pick, is_admin=is_admin, data=data,
        ready=set(brackets.ready_games(games, results)) if is_admin and br["status"] == "open" else set(),
        undoable={gid for gid in results if brackets.undoable(games, results, gid)
                  and bracket_markets(db, bid).get(gid, {"status": ""})["status"] != "resolved"}
                 if is_admin and br["status"] == "open" else set(),
        playable=len(brackets.playable(games)), decided=len(results),
        prizes=[br["prize1"], br["prize2"], br["prize3"]], an=bracket_analytics(db, br, standings))


@app.get("/brackets/<int:bid>/analytics")
def bracket_analytics_page(bid):
    db = get_db()
    br = db.execute("SELECT * FROM brackets WHERE id = ?", (bid,)).fetchone()
    if br is None:
        abort(404)
    standings = bracket_standings(db, bid)
    mine = None
    if g.user:
        mine = next((e for e in standings if e["user_id"] == g.user["id"]), None)
    return render_template("bracket_analytics.html", br=br, teams=json.loads(br["teams"]), locked=bracket_locked(br),
                           standings=standings, mine=mine, an=bracket_analytics(db, br, standings))


@app.post("/brackets/<int:bid>/picks")
@login_required
def bracket_save(bid):
    picks = {}
    for key, value in request.form.items():
        if key.startswith("g") and key[1:].isdigit() and value.strip().isdigit():
            picks[int(key[1:])] = int(value)
    try:
        made, total = save_bracket_picks(get_db(), g.user["id"], bid, picks)
        sync_bracket_market_prices(get_db(), bid)
    except TradeError as e:
        flash(str(e), "error")
    else:
        flash(f"Bracket saved: {made} of {total} games picked." + ("" if made == total else
              " You can come back and finish it until it locks."), "success")
    return redirect(url_for("bracket_page", bid=bid))


@app.post("/brackets/<int:bid>/result")
@admin_required
def bracket_result(bid):
    db = get_db()
    try:
        gid, team = int(request.form.get("game", "")), int(request.form.get("team", ""))
        winners, finished = set_bracket_result(db, bid, gid, team, g.user["id"])
    except ValueError:
        flash("Pick a game and a winner.", "error")
        return redirect(url_for("bracket_page", bid=bid))
    except TradeError as e:
        flash(str(e), "error")
        return redirect(url_for("bracket_page", bid=bid))
    br = db.execute("SELECT * FROM brackets WHERE id = ?", (bid,)).fetchone()
    name = json.loads(br["teams"])[team]
    log_audit("bracket.result", "bracket", bid, br["title"], f"Game {gid + 1}: {name} won")
    flash(f"{name} advances. {winners} bracket{'s' if winners != 1 else ''} picked it"
          + (f" and got Ⓜ{br['pick_reward']:,.2f}" if br["pick_reward"] > 0 and winners else "") + "."
          + (" That was the final: prizes are paid." if finished else ""), "success")
    return redirect(url_for("bracket_page", bid=bid))


@app.post("/brackets/<int:bid>/undo")
@admin_required
def bracket_undo(bid):
    db = get_db()
    try:
        gid = int(request.form.get("game", ""))
        undo_bracket_result(db, bid, gid)
    except (ValueError, TradeError) as e:
        flash(str(e) if isinstance(e, TradeError) else "Pick a game.", "error")
        return redirect(url_for("bracket_page", bid=bid))
    br = db.execute("SELECT title FROM brackets WHERE id = ?", (bid,)).fetchone()
    log_audit("bracket.undo", "bracket", bid, br["title"], f"Game {gid + 1}")
    flash("Result taken back, along with the rewards it paid.", "success")
    return redirect(url_for("bracket_page", bid=bid))


@app.post("/brackets/<int:bid>/cancel")
@admin_required
def bracket_cancel(bid):
    db = get_db()
    try:
        cancel_bracket(db, bid)
    except TradeError as e:
        flash(str(e), "error")
        return redirect(url_for("bracket_page", bid=bid))
    br = db.execute("SELECT title FROM brackets WHERE id = ?", (bid,)).fetchone()
    log_audit("bracket.cancel", "bracket", bid, br["title"])
    flash("Bracket cancelled and entry fees refunded.", "success")
    return redirect(url_for("bracket_page", bid=bid))


@app.errorhandler(400)
@app.errorhandler(403)
@app.errorhandler(404)
@app.errorhandler(413)
@app.errorhandler(500)
def error_page(e):
    if e.code == 500:
        orig = getattr(e, "original_exception", None)
        log_event("server_error", detail=f"{request.method} {request.path}: {type(orig).__name__ if orig else 'error'}")
    elif e.code == 413:
        log_event("too_large", detail=f"{request.method} {request.path}")
    return render_template("error.html", error=e, reference=g.get("request_id")), e.code


@app.get("/version")
def version_info():
    """What code this server is running, to check that a deploy took. Admins also see where it's running from."""
    info = {"running_commit": RUNNING_COMMIT or None, "files_on_disk_commit": git_commit() or None,
            "assets": ASSET_VERSION, "started_at": STARTED_AT}
    if g.user and g.user["is_admin"]:
        info["code_folder"] = BASE_DIR
    return jsonify(info)


def _preload_templates():
    """Compile every template now. A running web app then keeps serving the templates it started with, so a
    `git pull` without a reload can't pair new templates with old code (which breaks pages). Reload to update."""
    for name in app.jinja_env.list_templates():
        try:
            app.jinja_env.get_template(name)
        except Exception:
            logging.exception("could not compile template %s", name)


_preload_templates()


if __name__ == "__main__":
    # Local runs only (the deployed site imports app via WSGI): add the sample markets so the site isn't empty.
    # seed.py imports `app`, so point that name at this module instead of loading a second copy.
    sys.modules.setdefault("app", sys.modules[__name__])
    import seed
    _seed_db = connect()
    _added = seed.add_samples(_seed_db)
    _seed_db.close()
    if _added:
        print(f"Added {_added} sample market(s).")
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 8000)), debug=os.environ.get("FLASK_DEBUG") == "1")
