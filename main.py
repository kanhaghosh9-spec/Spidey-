
import os
import json
import html
import random
import logging
import asyncio
import signal
import io
import sqlite3
import time
import urllib.request
import urllib.error
import threading
from types import SimpleNamespace
from zoneinfo import ZoneInfo
from datetime import timedelta
from dataclasses import dataclass, field
from typing import Optional
from PIL import Image, ImageDraw, ImageFont
from aiohttp import web

from dotenv import load_dotenv
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup, InputMediaPhoto
from telegram.constants import ChatType
from telegram.ext import (
    Application, ApplicationHandlerStop, CommandHandler, CallbackQueryHandler, MessageHandler,
    ContextTypes, filters, Defaults
)

load_dotenv()
BOT_START_TIME = time.monotonic()
BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
# Optional MTProto credentials used only for AUTO auction member import. Never hardcode these.
PYROGRAM_API_ID = os.getenv("API_ID", "").strip()
PYROGRAM_API_HASH = os.getenv("API_HASH", "").strip()
PYROGRAM_SESSION = os.getenv("SESSION_STRING", "").strip()
OWNER_ID = int(os.getenv("OWNER_ID", "0") or 0)
BOT_USERNAME = os.getenv("BOT_USERNAME", "SpideyCricketBot").strip().lstrip("@") or "SpideyCricketBot"
MEDIA_FILE = "media_keys.json"  # Legacy import source; active storage is SQLite.
MEDIA_DB_FILE = os.getenv("MEDIA_DB_FILE", "spidey_media.sqlite3")
STATS_DB_FILE = os.getenv("STATS_DB_FILE", "spidey_stats.sqlite3")
BOT_PLAYER_ID = -987654321
BOT_PLAYER_NAME = "Pyara Makda"
LOBBY_TEMPLATE = "spidey_solo_lobby_template.png"
POM_TEMPLATE = "spidey_pom_template.png"

MEDIA_KEYS = [
    "solo", "runup", "stance", "1run", "2runs", "3runs",
    "4runs", "5runs", "6runs", "0", "wicket", "duck", "new_batter", "50", "100", "toss", "innings_break", "dot", "batting_squad", "bowling_squad", "StartCricket", "team", "Striker", "NonStriker", "Score", "potm_default", "start", "help", "test_striker", "test_nonstriker", "test_newbatter", "test_0", "test_1", "test_2", "test_3", "test_4", "test_5", "test_6", "hattrick", "AUCTION_BID_MEDIA", "AUCTION_SOLD_MEDIA", "AUCTION_SQUAD_MEDIA", "TOURNAMENT_CHAMPIONS_MEDIA", "TOURNAMENT_ORANGE_CAP_MEDIA", "TOURNAMENT_PURPLE_CAP_MEDIA", "TOURNAMENT_ORANGE_LEAD_MEDIA", "TOURNAMENT_PURPLE_LEAD_MEDIA", "MAKDAFORCE_MEDIA", "stats"
]

RUN_COMMENTARY = {
    1: [
        "🏃 Quick single! Smart running between the wickets!",
        "⚡ Just a single, keeping the scoreboard moving!",
        "🎯 Nicely placed! One run added!"
    ],
    2: [
        "🔥 Excellent running! Two more!",
        "🏃 Great running between the wickets!",
        "⚡ They come back for two!"
    ],
    3: [
        "💥 Brilliant placement! Three runs collected!",
        "🏃 Excellent running between the wickets!",
        "🔥 What a shot! Three on the board!"
    ],
    4: [
        "🏏 FOUR! Cracked away to the boundary!",
        "💥 Beautiful timing! That's four!",
        "🚀 Racing away! BOUNDARY!"
    ],
    5: [
        "⚡ FIVE! What an unexpected bonus!",
        "🔥 Brilliant running! Five added!",
        "🏃 That's five! The pressure is building!"
    ],
    6: [
        "🚀 SIX! OUT OF THE PARK!",
        "💥 Maximum! What a massive hit!",
        "🏏 Straight into the stands! SIX!"
    ],
}
WICKET_COMMENTARY = [
    "🚨 WICKET! WHAT A DELIVERY! ❌",
    "💥 THAT'S A BIG BREAKTHROUGH! WICKET!",
    "🥎 HOWZAT! THE BATTER IS OUT!"
]

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s"
)
log = logging.getLogger("spidey-cricket")

def _media_db():
    conn = sqlite3.connect(MEDIA_DB_FILE)
    conn.execute(
        "CREATE TABLE IF NOT EXISTS media_store (media_key TEXT PRIMARY KEY, payload TEXT NOT NULL)"
    )
    return conn

def load_media():
    """Load global media from SQLite, importing the old JSON file once if needed."""
    conn = None
    try:
        conn = _media_db()
        rows = conn.execute("SELECT media_key, payload FROM media_store").fetchall()
        if rows:
            result = {}
            for key, payload in rows:
                try:
                    result[key] = json.loads(payload)
                except json.JSONDecodeError:
                    log.warning("Skipping invalid media database entry: %s", key)
            return result
        # One-time migration from the previous JSON-backed version.
        try:
            with open(MEDIA_FILE, "r", encoding="utf-8") as f:
                legacy = json.load(f)
        except (OSError, json.JSONDecodeError):
            legacy = {}
        if isinstance(legacy, dict) and legacy:
            conn.executemany(
                "INSERT OR REPLACE INTO media_store(media_key, payload) VALUES (?, ?)",
                [(str(key), json.dumps(value, ensure_ascii=False)) for key, value in legacy.items()]
            )
            conn.commit()
            return legacy
    except sqlite3.Error:
        log.exception("Could not load media database; falling back to legacy JSON")
        try:
            with open(MEDIA_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                return data if isinstance(data, dict) else {}
        except (OSError, json.JSONDecodeError):
            return {}
    finally:
        if conn is not None:
            conn.close()
    return {}

def save_media():
    """Persist the current global media mapping in SQLite."""
    conn = None
    try:
        conn = _media_db()
        conn.execute("DELETE FROM media_store")
        conn.executemany(
            "INSERT INTO media_store(media_key, payload) VALUES (?, ?)",
            [(str(key), json.dumps(value, ensure_ascii=False)) for key, value in MEDIA.items()]
        )
        conn.commit()
    except sqlite3.Error:
        log.exception("Could not save media database")
        raise
    finally:
        if conn is not None:
            conn.close()

MEDIA = load_media()
MEDIA_ROTATION = {}

def _media_item(key):
    value = MEDIA.get(key)
    if isinstance(value, list):
        if not value: return None
        index = MEDIA_ROTATION.get(key, 0) % len(value)
        MEDIA_ROTATION[key] = index + 1
        return value[index]
    return value

# ---------------- PERSISTENT CAREER STATS ----------------
def _stats_db():
    conn = sqlite3.connect(STATS_DB_FILE, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("""CREATE TABLE IF NOT EXISTS career_stats (
        user_id INTEGER PRIMARY KEY,
        username TEXT NOT NULL DEFAULT '',
        player_name TEXT NOT NULL DEFAULT 'Player',
        matches_played INTEGER NOT NULL DEFAULT 0,
        wins INTEGER NOT NULL DEFAULT 0,
        losses INTEGER NOT NULL DEFAULT 0,
        draws INTEGER NOT NULL DEFAULT 0,
        runs INTEGER NOT NULL DEFAULT 0,
        balls_faced INTEGER NOT NULL DEFAULT 0,
        fours INTEGER NOT NULL DEFAULT 0,
        sixes INTEGER NOT NULL DEFAULT 0,
        outs INTEGER NOT NULL DEFAULT 0,
        wickets INTEGER NOT NULL DEFAULT 0,
        runs_conceded INTEGER NOT NULL DEFAULT 0,
        balls_bowled INTEGER NOT NULL DEFAULT 0,
        highest_score INTEGER NOT NULL DEFAULT 0,
        fifties INTEGER NOT NULL DEFAULT 0,
        centuries INTEGER NOT NULL DEFAULT 0,
        best_bowling_wickets INTEGER NOT NULL DEFAULT 0,
        best_bowling_runs INTEGER NOT NULL DEFAULT 0,
        player_of_match INTEGER NOT NULL DEFAULT 0,
        exp INTEGER NOT NULL DEFAULT 0,
        ducks INTEGER NOT NULL DEFAULT 0,
        hat_tricks INTEGER NOT NULL DEFAULT 0,
        three_wicket_hauls INTEGER NOT NULL DEFAULT 0,
        five_wicket_hauls INTEGER NOT NULL DEFAULT 0,
        solo_matches INTEGER NOT NULL DEFAULT 0,
        team_matches INTEGER NOT NULL DEFAULT 0,
        friends_matches INTEGER NOT NULL DEFAULT 0,
        highest_score_balls INTEGER NOT NULL DEFAULT 0,
        updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    )""")
    existing_columns = {row[1] for row in conn.execute("PRAGMA table_info(career_stats)")}
    for column, definition in (
        ("exp", "INTEGER NOT NULL DEFAULT 0"),
        ("ducks", "INTEGER NOT NULL DEFAULT 0"),
        ("hat_tricks", "INTEGER NOT NULL DEFAULT 0"),
        ("three_wicket_hauls", "INTEGER NOT NULL DEFAULT 0"),
        ("five_wicket_hauls", "INTEGER NOT NULL DEFAULT 0"),
        ("solo_matches", "INTEGER NOT NULL DEFAULT 0"),
        ("team_matches", "INTEGER NOT NULL DEFAULT 0"),
        ("friends_matches", "INTEGER NOT NULL DEFAULT 0"),
        ("highest_score_balls", "INTEGER NOT NULL DEFAULT 0"),
    ):
        if column not in existing_columns:
            conn.execute(f"ALTER TABLE career_stats ADD COLUMN {column} {definition}")
    conn.execute("""CREATE TABLE IF NOT EXISTS completed_matches (
        match_key TEXT PRIMARY KEY,
        chat_id INTEGER NOT NULL,
        match_code TEXT NOT NULL,
        mode TEXT NOT NULL,
        result TEXT NOT NULL DEFAULT '',
        completed_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    )""")
    conn.execute("""CREATE TABLE IF NOT EXISTS user_wallets (
        user_id INTEGER PRIMARY KEY,
        coins INTEGER NOT NULL DEFAULT 0,
        updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    )""")
    conn.execute("""CREATE TABLE IF NOT EXISTS tournaments (
        tournament_id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'active',
        created_by INTEGER NOT NULL, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    )""")
    tour_cols = {row[1] for row in conn.execute("PRAGMA table_info(tournaments)")}
    if "playing_size" not in tour_cols:
        conn.execute("ALTER TABLE tournaments ADD COLUMN playing_size INTEGER NOT NULL DEFAULT 11")
    if "auction_id" not in tour_cols:
        conn.execute("ALTER TABLE tournaments ADD COLUMN auction_id INTEGER")
    conn.execute("""CREATE TABLE IF NOT EXISTS tournament_venues (
        tournament_id INTEGER NOT NULL, chat_id INTEGER NOT NULL, PRIMARY KEY(tournament_id,chat_id)
    )""")
    conn.execute("""CREATE TABLE IF NOT EXISTS tournament_teams (
        tournament_id INTEGER NOT NULL, team_name TEXT NOT NULL, captain_id INTEGER,
        PRIMARY KEY(tournament_id,team_name)
    )""")
    tour_team_cols = {row[1] for row in conn.execute("PRAGMA table_info(tournament_teams)")}
    if "vice_captain_id" not in tour_team_cols:
        conn.execute("ALTER TABLE tournament_teams ADD COLUMN vice_captain_id INTEGER")
    if "forfeited" not in tour_team_cols:
        conn.execute("ALTER TABLE tournament_teams ADD COLUMN forfeited INTEGER NOT NULL DEFAULT 0")
    conn.execute("""CREATE TABLE IF NOT EXISTS tournament_fixtures (
        fixture_id INTEGER PRIMARY KEY AUTOINCREMENT, tournament_id INTEGER NOT NULL, team1 TEXT NOT NULL,
        team2 TEXT NOT NULL, scheduled_at TEXT NOT NULL, venue_chat_id INTEGER NOT NULL,
        status TEXT NOT NULL DEFAULT 'scheduled', ready1 INTEGER NOT NULL DEFAULT 0, ready2 INTEGER NOT NULL DEFAULT 0,
        toss_winner TEXT, toss_choice TEXT, xi1 TEXT NOT NULL DEFAULT '[]', xi2 TEXT NOT NULL DEFAULT '[]',
        winner TEXT, result TEXT NOT NULL DEFAULT '', reminder30 INTEGER NOT NULL DEFAULT 0,
        reminder5 INTEGER NOT NULL DEFAULT 0, started_notice INTEGER NOT NULL DEFAULT 0
    )""")
    conn.execute("""CREATE TABLE IF NOT EXISTS tournament_player_stats (
        tournament_id INTEGER NOT NULL, user_id INTEGER NOT NULL, player_name TEXT NOT NULL DEFAULT 'Player',
        matches INTEGER NOT NULL DEFAULT 0, runs INTEGER NOT NULL DEFAULT 0, balls INTEGER NOT NULL DEFAULT 0,
        fours INTEGER NOT NULL DEFAULT 0, sixes INTEGER NOT NULL DEFAULT 0, wickets INTEGER NOT NULL DEFAULT 0,
        conceded INTEGER NOT NULL DEFAULT 0, bowl_balls INTEGER NOT NULL DEFAULT 0, outs INTEGER NOT NULL DEFAULT 0,
        fifties INTEGER NOT NULL DEFAULT 0, hundreds INTEGER NOT NULL DEFAULT 0,
        three_hauls INTEGER NOT NULL DEFAULT 0, five_hauls INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY(tournament_id,user_id)
    )""")
    tour_player_cols = {row[1] for row in conn.execute("PRAGMA table_info(tournament_player_stats)")}
    if "team_name" not in tour_player_cols:
        conn.execute("ALTER TABLE tournament_player_stats ADD COLUMN team_name TEXT NOT NULL DEFAULT ''")
    for col, ddl in (("highest_score", "INTEGER NOT NULL DEFAULT 0"), ("best_bowling_wickets", "INTEGER NOT NULL DEFAULT 0"), ("best_bowling_runs", "INTEGER NOT NULL DEFAULT 0"), ("wins", "INTEGER NOT NULL DEFAULT 0"), ("losses", "INTEGER NOT NULL DEFAULT 0"), ("motm", "INTEGER NOT NULL DEFAULT 0"), ("catches", "INTEGER NOT NULL DEFAULT 0"), ("hat_tricks", "INTEGER NOT NULL DEFAULT 0"), ("maidens", "INTEGER NOT NULL DEFAULT 0"), ("dot_balls", "INTEGER NOT NULL DEFAULT 0"), ("fastest_fifty_balls", "INTEGER NOT NULL DEFAULT 0"), ("fastest_hundred_balls", "INTEGER NOT NULL DEFAULT 0"), ("highest_score_balls", "INTEGER NOT NULL DEFAULT 0")):
        if col not in tour_player_cols:
            conn.execute(f"ALTER TABLE tournament_player_stats ADD COLUMN {col} {ddl}")
    for col, ddl in (("awards_scheduled", "INTEGER NOT NULL DEFAULT 0"), ("last_orange_leader", "INTEGER"), ("last_purple_leader", "INTEGER"), ("daily_lead_date", "TEXT")):
        tour_cols = {row[1] for row in conn.execute("PRAGMA table_info(tournaments)")}
        if col not in tour_cols: conn.execute(f"ALTER TABLE tournaments ADD COLUMN {col} {ddl}")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_career_username ON career_stats(username COLLATE NOCASE)")
    conn.execute("""CREATE TABLE IF NOT EXISTS sudo_users (
        user_id INTEGER PRIMARY KEY,
        added_by INTEGER NOT NULL,
        added_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    )""")
    conn.commit()
    return conn


def _record_career_match(match_key, chat_id, match_code, mode, players, winner_side=None, pom_id=None, result=""):
    """Idempotently save one normally completed match. Manual /endmatch never calls this."""
    conn = _stats_db()
    try:
        conn.execute("BEGIN IMMEDIATE")
        cur = conn.execute(
            "INSERT OR IGNORE INTO completed_matches(match_key,chat_id,match_code,mode,result) VALUES (?,?,?,?,?)",
            (str(match_key), int(chat_id), str(match_code), str(mode), str(result or ""))
        )
        if cur.rowcount == 0:
            conn.rollback()
            return False
        for item in players:
            uid = int(item.get("user_id") or 0)
            if not uid or uid == BOT_PLAYER_ID:
                continue
            name = str(item.get("name") or "Player")[:128]
            username = str(item.get("username") or "").lstrip("@")[:64]
            bat_runs = max(0, int(item.get("runs", 0) or 0))
            bat_balls = max(0, int(item.get("balls_faced", 0) or 0))
            fours = max(0, int(item.get("fours", 0) or 0))
            sixes = max(0, int(item.get("sixes", 0) or 0))
            outs = max(0, int(item.get("outs", 0) or 0))
            wickets = max(0, int(item.get("wickets", 0) or 0))
            conceded = max(0, int(item.get("runs_conceded", 0) or 0))
            bowled = max(0, int(item.get("balls_bowled", 0) or 0))
            side = item.get("side")
            win = int(winner_side is not None and side == winner_side)
            loss = int(winner_side is not None and side is not None and side != winner_side)
            draw = int(winner_side is None and side is not None and mode == "team")
            best_w = wickets
            best_r = conceded
            is_duck = int(bat_runs == 0 and outs > 0)
            three_haul = int(3 <= wickets < 5)
            five_haul = int(wickets >= 5)
            solo_count = int(mode == "solo")
            team_count = int(mode == "team")
            friends_count = int(mode == "1v1")
            conn.execute("""INSERT INTO career_stats(
                user_id,username,player_name,matches_played,wins,losses,draws,runs,balls_faced,
                fours,sixes,outs,wickets,runs_conceded,balls_bowled,highest_score,fifties,centuries,
                best_bowling_wickets,best_bowling_runs,player_of_match,ducks,three_wicket_hauls,
                five_wicket_hauls,solo_matches,team_matches,friends_matches,highest_score_balls,updated_at
            ) VALUES (?,?,?,1,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,CURRENT_TIMESTAMP)
            ON CONFLICT(user_id) DO UPDATE SET
                username=CASE WHEN excluded.username<>'' THEN excluded.username ELSE career_stats.username END,
                player_name=excluded.player_name,
                matches_played=career_stats.matches_played+1,
                wins=career_stats.wins+excluded.wins, losses=career_stats.losses+excluded.losses,
                draws=career_stats.draws+excluded.draws, runs=career_stats.runs+excluded.runs,
                balls_faced=career_stats.balls_faced+excluded.balls_faced,
                fours=career_stats.fours+excluded.fours, sixes=career_stats.sixes+excluded.sixes,
                outs=career_stats.outs+excluded.outs, wickets=career_stats.wickets+excluded.wickets,
                runs_conceded=career_stats.runs_conceded+excluded.runs_conceded,
                balls_bowled=career_stats.balls_bowled+excluded.balls_bowled,
                highest_score=MAX(career_stats.highest_score,excluded.highest_score),
                fifties=career_stats.fifties+excluded.fifties, centuries=career_stats.centuries+excluded.centuries,
                best_bowling_wickets=CASE WHEN excluded.best_bowling_wickets>career_stats.best_bowling_wickets
                    OR (excluded.best_bowling_wickets=career_stats.best_bowling_wickets AND excluded.best_bowling_runs<career_stats.best_bowling_runs)
                    THEN excluded.best_bowling_wickets ELSE career_stats.best_bowling_wickets END,
                best_bowling_runs=CASE WHEN excluded.best_bowling_wickets>career_stats.best_bowling_wickets
                    OR (excluded.best_bowling_wickets=career_stats.best_bowling_wickets AND excluded.best_bowling_runs<career_stats.best_bowling_runs)
                    THEN excluded.best_bowling_runs ELSE career_stats.best_bowling_runs END,
                player_of_match=career_stats.player_of_match+excluded.player_of_match,
                ducks=career_stats.ducks+excluded.ducks,
                three_wicket_hauls=career_stats.three_wicket_hauls+excluded.three_wicket_hauls,
                five_wicket_hauls=career_stats.five_wicket_hauls+excluded.five_wicket_hauls,
                solo_matches=career_stats.solo_matches+excluded.solo_matches,
                team_matches=career_stats.team_matches+excluded.team_matches,
                friends_matches=career_stats.friends_matches+excluded.friends_matches,
                highest_score_balls=CASE WHEN excluded.highest_score>career_stats.highest_score
                    THEN excluded.highest_score_balls ELSE career_stats.highest_score_balls END,
                updated_at=CURRENT_TIMESTAMP""", (
                    uid, username, name, win, loss, draw, bat_runs, bat_balls, fours, sixes, outs,
                    wickets, conceded, bowled, bat_runs, int(50 <= bat_runs < 100), int(bat_runs >= 100),
                    best_w, best_r, int(uid == pom_id), is_duck, three_haul, five_haul,
                    solo_count, team_count, friends_count, bat_balls
                ))
            hat_tricks = max(0, int(item.get("hat_tricks", 0) or 0))
            if hat_tricks:
                conn.execute("UPDATE career_stats SET hat_tricks=hat_tricks+? WHERE user_id=?",
                             (hat_tricks, uid))
            # Automatic EXP and coin rewards are recorded only for completed matches.
            exp_reward = 50 + (25 if win else 0) + (50 if uid == pom_id else 0)
            coin_reward = (100 if win else 0) + (300 if uid == pom_id else 0)
            if bat_runs >= 100:
                exp_reward += 50; coin_reward += 700
            elif bat_runs >= 50:
                exp_reward += 25; coin_reward += 500
            if wickets >= 5:
                exp_reward += 50; coin_reward += 700
            elif wickets >= 3:
                exp_reward += 25; coin_reward += 500
            conn.execute("UPDATE career_stats SET exp=exp+? WHERE user_id=?", (exp_reward, uid))
            conn.execute("""INSERT INTO user_wallets(user_id,coins) VALUES(?,?)
                ON CONFLICT(user_id) DO UPDATE SET coins=user_wallets.coins+excluded.coins,
                updated_at=CURRENT_TIMESTAMP""", (uid, coin_reward))
        # If this completed match belongs to a scheduled tournament fixture, save tournament-only stats.
        fixture = conn.execute("SELECT * FROM tournament_fixtures WHERE venue_chat_id=? AND status='live' ORDER BY fixture_id DESC LIMIT 1", (int(chat_id),)).fetchone()
        if fixture and str(mode) == "team":
            for item in players:
                uid = int(item.get("user_id") or 0)
                if not uid or uid == BOT_PLAYER_ID: continue
                runs = max(0, int(item.get("runs", 0) or 0)); wickets = max(0, int(item.get("wickets", 0) or 0))
                balls_faced = max(0, int(item.get("balls_faced", 0) or 0))
                conn.execute("""INSERT INTO tournament_player_stats(tournament_id,user_id,player_name,matches,runs,balls,fours,sixes,wickets,conceded,bowl_balls,outs,fifties,hundreds,three_hauls,five_hauls,team_name,highest_score,best_bowling_wickets,best_bowling_runs)
                    VALUES(?,?,?,1,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                    ON CONFLICT(tournament_id,user_id) DO UPDATE SET player_name=excluded.player_name,
                    matches=tournament_player_stats.matches+1,runs=tournament_player_stats.runs+excluded.runs,
                    balls=tournament_player_stats.balls+excluded.balls,fours=tournament_player_stats.fours+excluded.fours,
                    sixes=tournament_player_stats.sixes+excluded.sixes,wickets=tournament_player_stats.wickets+excluded.wickets,
                    conceded=tournament_player_stats.conceded+excluded.conceded,bowl_balls=tournament_player_stats.bowl_balls+excluded.bowl_balls,
                    outs=tournament_player_stats.outs+excluded.outs,fifties=tournament_player_stats.fifties+excluded.fifties,
                    hundreds=tournament_player_stats.hundreds+excluded.hundreds,three_hauls=tournament_player_stats.three_hauls+excluded.three_hauls,
                    five_hauls=tournament_player_stats.five_hauls+excluded.five_hauls,team_name=excluded.team_name,
                    highest_score=MAX(tournament_player_stats.highest_score,excluded.highest_score),
                    best_bowling_wickets=MAX(tournament_player_stats.best_bowling_wickets,excluded.best_bowling_wickets),
                    best_bowling_runs=CASE WHEN excluded.best_bowling_wickets>tournament_player_stats.best_bowling_wickets THEN excluded.best_bowling_runs ELSE tournament_player_stats.best_bowling_runs END""",
                    (fixture["tournament_id"], uid, str(item.get("name") or "Player"), runs,
                     int(item.get("balls_faced",0) or 0), int(item.get("fours",0) or 0), int(item.get("sixes",0) or 0),
                     wickets, int(item.get("runs_conceded",0) or 0), int(item.get("balls_bowled",0) or 0),
                     int(item.get("outs",0) or 0), int(runs>=50 and runs<100), int(runs>=100), int(3<=wickets<5), int(wickets>=5), fixture["team1"] if item.get("side")=="a" else fixture["team2"], runs, wickets, int(item.get("runs_conceded",0) or 0)))
                # Supplemental per-player tournament counters.
                player_side = item.get("side")
                won = bool(winner_side and player_side == winner_side)
                lost = bool(winner_side and player_side in ("a", "b") and player_side != winner_side)
                conn.execute("UPDATE tournament_player_stats SET wins=wins+?,losses=losses+?,motm=motm+?,hat_tricks=hat_tricks+?,dot_balls=dot_balls+?,highest_score_balls=CASE WHEN ?=highest_score AND ?>0 AND (highest_score_balls=0 OR ?<highest_score_balls) THEN ? ELSE highest_score_balls END,fastest_fifty_balls=CASE WHEN ?>=50 AND ?>0 AND (fastest_fifty_balls=0 OR ?<fastest_fifty_balls) THEN ? ELSE fastest_fifty_balls END,fastest_hundred_balls=CASE WHEN ?>=100 AND ?>0 AND (fastest_hundred_balls=0 OR ?<fastest_hundred_balls) THEN ? ELSE fastest_hundred_balls END WHERE tournament_id=? AND user_id=?",
                             (int(won), int(lost), int(uid == pom_id), int(item.get("hat_tricks", 0) or 0), int(item.get("dot_balls", 0) or 0), runs, balls_faced, balls_faced, balls_faced, runs, balls_faced, balls_faced, balls_faced, runs, balls_faced, balls_faced, balls_faced, fixture["tournament_id"], uid))
            winner = fixture["team1"] if winner_side == "a" else fixture["team2"] if winner_side == "b" else "Draw"
            conn.execute("UPDATE tournament_fixtures SET status='completed',winner=?,result=? WHERE fixture_id=?",
                         (winner, str(result or "Completed"), fixture["fixture_id"]))
        conn.commit()
        return True
    except Exception:
        conn.rollback()
        log.exception("Could not save completed career stats for %s", match_key)
        raise
    finally:
        conn.close()


def _solo_stats_payload(match):
    players = []
    for p in match.players.values():
        players.append({"user_id": p.user_id, "name": p.name, "username": p.username,
            "runs": p.runs, "balls_faced": p.balls_faced, "fours": p.fours, "sixes": p.sixes,
            "outs": p.outs, "wickets": p.wickets, "runs_conceded": p.runs_conceded,
            "balls_bowled": p.balls_bowled, "hat_tricks": match.hat_tricks.get(p.user_id, 0)})
    pom = max(match.players.values(), key=lambda p: (p.runs + p.wickets * 20, p.runs, p.wickets), default=None)
    if pom:
        match_mode = "1v1" if getattr(match, "mode", "solo") == "1v1" else "solo"
        _record_career_match(f"{match_mode}:{match.chat_id}:{match.code}", match.chat_id, match.code,
            match_mode, players, pom_id=pom.user_id, result="completed")


def _team_stats_payload(tm, winner_side, pom):
    players = []
    for side in ("a", "b"):
        for p in tm.teams[side].values():
            bat = tm.match_batter_stats.get(p.id, {})
            bowl = tm.match_bowler_stats.get(p.id, {})
            players.append({"user_id": p.id, "name": getattr(p, "full_name", None) or getattr(p, "first_name", None) or str(p.id),
                "username": getattr(p, "username", None), "side": side,
                "runs": bat.get("runs", 0), "balls_faced": bat.get("balls", 0),
                "fours": bat.get("fours", 0), "sixes": bat.get("sixes", 0), "outs": bat.get("outs", 0),
                "wickets": bowl.get("wickets", 0), "runs_conceded": bowl.get("runs", 0),
                "balls_bowled": bowl.get("balls", 0), "dot_balls": tm.bowler_stats.get(p.id, {}).get("dots", 0), "hat_tricks": tm.hat_tricks.get(p.id, 0)})
    _record_career_match(f"team:{tm.chat_id}:{tm.code}", tm.chat_id, tm.code,
        "team", players, winner_side=winner_side, pom_id=getattr(pom, "id", None), result="completed")


def _exp_rank(exp):
    exp = max(0, int(exp or 0))
    tiers = (
        (12000, "🐐 Legend"),
        (8000, "👑 Master"),
        (5000, "💎 Expert"),
        (3000, "🥇 Pro"),
        (1500, "🥈 Amateur"),
        (500, "🥉 Rookie"),
        (0, "🔰 Newbie"),
    )
    return next(title for minimum, title in tiers if exp >= minimum)


def _format_career_stats(row):
    if not row:
        return None
    r = dict(row)
    batting_average = r["runs"] / r["outs"] if r["outs"] else float(r["runs"])
    strike_rate = r["runs"] * 100 / r["balls_faced"] if r["balls_faced"] else 0.0
    economy = r["runs_conceded"] * 6 / r["balls_bowled"] if r["balls_bowled"] else 0.0
    overs = f"{r['balls_bowled']//6}.{r['balls_bowled']%6}"
    highest_balls = int(r.get("highest_score_balls", 0) or 0)
    player_name = esc(r.get("player_name") or "Player")
    user_id = int(r["user_id"])
    player_mention = f'<a href="tg://user?id={user_id}">{player_name}</a>'
    exp = int(r.get("exp", 0) or 0)
    wallet_conn = _stats_db()
    try:
        wallet_row = wallet_conn.execute("SELECT coins FROM user_wallets WHERE user_id=?", (user_id,)).fetchone()
        coins = int(wallet_row["coins"]) if wallet_row else 0
    finally:
        wallet_conn.close()
    rank = _exp_rank(exp)
    return (
        f"🏏 <b>{rank} — Player Stats</b>\n"
        "━━━━━━━━━━━━━━━━━━\n"
        f"👤 {player_mention}\n"
        f"⭐ EXP: <b>{exp}</b>  |  🪙 Coins: <b>{coins}</b>\n\n"
        "🏏 <b>BATTING</b>\n"
        f" ├─ 🏏 Runs ▸ {r['runs']}\n"
        f" ├─ 📊 Average ▸ {batting_average:.2f}\n"
        f" ├─ ⚡ Strike Rate ▸ {strike_rate:.2f}\n"
        f" ├─ 🎯 Highest Score ▸ {r['highest_score']} ({highest_balls}b)\n"
        f" ├─ 4️⃣ Fours ▸ {r['fours']}\n"
        f" ├─ 6️⃣ Sixes ▸ {r['sixes']}\n"
        f" ├─ 5️⃣0️⃣ Fifties ▸ {r['fifties']}\n"
        f" ├─ 💯 Hundreds ▸ {r['centuries']}\n"
        f" └─ 🦆 Ducks ▸ {r.get('ducks', 0)}\n\n"
        "🥎 <b>BOWLING</b>\n"
        f" ├─ ☝️ Wickets ▸ {r['wickets']}\n"
        f" ├─ 📉 Economy ▸ {economy:.2f}\n"
        f" ├─ ⏱️ Overs ▸ {overs}\n"
        f" ├─ 🎩 Hat-tricks ▸ {r.get('hat_tricks', 0)}\n"
        f" ├─ 🎯 3️⃣ WICKET HAUL ▸ {r.get('three_wicket_hauls', 0)}\n"
        f" └─ 🏆 5️⃣ WICKET HAUL ▸ {r.get('five_wicket_hauls', 0)}\n\n"
        "🏆 <b>MATCHES &amp; AWARDS</b>\n"
        f" ├─ 👤 Solo ▸ {r.get('solo_matches', 0)}\n"
        f" ├─ 👥 Team ▸ {r.get('team_matches', 0)}\n"
        f" ├─ 🌟 MOTM ▸ {r['player_of_match']}\n"
        f" └─ 👬 Friends ▸ {r.get('friends_matches', 0)}"
    )

async def mystats_cmd(update, context):
    uid = update.effective_user.id
    conn = _stats_db()
    try:
        row = conn.execute("SELECT * FROM career_stats WHERE user_id=?", (uid,)).fetchone()
    finally:
        conn.close()
    caption = _format_career_stats(row) if row else "📊 You don't have any completed-match career stats yet."
    await send_media(context.bot, update.effective_chat.id, "stats", caption)


async def stats_cmd(update, context):
    target_id = None
    username = None
    reply = update.effective_message.reply_to_message
    if reply and reply.from_user:
        target_id = reply.from_user.id
    elif context.args:
        value = context.args[0].strip()
        if value.isdigit():
            target_id = int(value)
        else:
            username = value.lstrip("@").lower()
    else:
        target_id = update.effective_user.id
    conn = _stats_db()
    try:
        if target_id is not None:
            row = conn.execute("SELECT * FROM career_stats WHERE user_id=?", (target_id,)).fetchone()
        else:
            row = conn.execute("SELECT * FROM career_stats WHERE lower(username)=? ORDER BY matches_played DESC LIMIT 1", (username,)).fetchone()
    finally:
        conn.close()
    caption = _format_career_stats(row) if row else "⚠️ No saved career stats found for that player. They must complete a match first."
    await send_media(context.bot, update.effective_chat.id, "stats", caption)


MATCHES = {}          # group chat_id -> Match
TEAM_MATCHES = {}     # group chat_id -> TeamMatch
PENDING_DM = {}       # user_id -> (chat_id, match_code, turn_id)
PENDING_TEAM_DM = {}  # user_id -> (chat_id, match_code, turn_id)
def _load_sudos():
    conn = _stats_db()
    try:
        return {int(row[0]) for row in conn.execute("SELECT user_id FROM sudo_users").fetchall()}
    finally:
        conn.close()


SUDOS = _load_sudos()
STARTCRICKET_MENUS = {}  # chat_id -> latest setup-menu message_id


async def _resolve_user_target(update, context, args=None):
    msg = update.effective_message
    reply = msg.reply_to_message if msg else None
    if reply and reply.from_user:
        u = reply.from_user
        return u.id, u.full_name, (u.username or "")
    args = list(context.args if args is None else args)
    if not args:
        return None
    token = args[0].strip()
    if token.isdigit():
        uid = int(token)
        return uid, token, ""
    if token.startswith("@"):
        uname = token[1:].lower()
        # Resolve only users the bot has previously observed and stored.
        conn = _stats_db()
        try:
            row = conn.execute(
                "SELECT user_id, username FROM career_stats WHERE lower(username)=? LIMIT 1",
                (uname,)
            ).fetchone()
        finally:
            conn.close()
        if row:
            return int(row["user_id"]), uname, uname
    return None


async def makdaforce_cmd(update, context):
    """Owner-only: grant persistent Sudo access by reply, ID, or known username."""
    if not OWNER_ID or update.effective_user.id != OWNER_ID:
        await update.effective_message.reply_text("🛡️ Only the bot owner can grant Sudo access.")
        return
    target = await _resolve_user_target(update, context)
    if not target:
        await update.effective_message.reply_text(
            "Usage: reply to a user with /makdaforce, or /makdaforce USER_ID / @username. "
            "The bot can resolve only usernames it has previously seen."
        )
        return
    target_id, target_name, _ = target
    if target_id == OWNER_ID:
        await update.effective_message.reply_text("The owner already has full access.")
        return
    conn = _stats_db()
    try:
        conn.execute("INSERT OR IGNORE INTO sudo_users(user_id, added_by) VALUES (?, ?)",
                     (target_id, update.effective_user.id))
        conn.commit()
        SUDOS.add(target_id)
    finally:
        conn.close()
    await send_media(
        context.bot, update.effective_chat.id, "MAKDAFORCE_MEDIA",
        f"🕷 Makdaforce Granted To {mention(target_id, target_name)}",
        reply_to_message_id=update.effective_message.message_id
    )


async def rmsudo_cmd(update, context):
    """Owner-only: revoke persistent Sudo access; owner is protected."""
    if not OWNER_ID or update.effective_user.id != OWNER_ID:
        await update.effective_message.reply_text("🛡️ Only the bot owner can remove Sudo access.")
        return
    if not context.args or not context.args[0].isdigit():
        await update.effective_message.reply_text("Usage: /rmsudo USER_ID")
        return
    target_id = int(context.args[0])
    if target_id == OWNER_ID:
        await update.effective_message.reply_text("❌ The bot owner cannot be removed from owner access.")
        return
    conn = _stats_db()
    try:
        cur = conn.execute("DELETE FROM sudo_users WHERE user_id=?", (target_id,))
        conn.commit()
        SUDOS.discard(target_id)
    finally:
        conn.close()
    if cur.rowcount:
        await update.effective_message.reply_text(f"✅ Sudo access removed from <code>{target_id}</code>.", parse_mode="HTML")
    else:
        await update.effective_message.reply_text("That user is not in the Sudo list.")


async def sudolist_cmd(update, context):
    if not OWNER_ID or update.effective_user.id != OWNER_ID:
        await update.effective_message.reply_text("🛡️ Only the bot owner can view the Sudo list.")
        return
    ids = sorted(SUDOS)
    if not ids:
        await update.effective_message.reply_text("📋 No Sudo users are currently registered.")
        return
    lines = ["🛡️ <b>SPIDEY SUDO USERS</b>", ""]
    lines.extend(f"• <code>{uid}</code>" for uid in ids)
    await update.effective_message.reply_text("\n".join(lines), parse_mode="HTML")

@dataclass
class Player:
    user_id: int
    name: str
    username: Optional[str] = None
    runs: int = 0
    wickets: int = 0
    outs: int = 0
    balls_faced: int = 0
    fours: int = 0
    sixes: int = 0
    recent_form: list = field(default_factory=list)
    batting_done: bool = False
    active: bool = True
    joined_order: int = 0
    runs_conceded: int = 0
    balls_bowled: int = 0

@dataclass
class Match:
    chat_id: int
    host_id: int
    host_name: str
    spell_balls: int
    code: str
    players: dict = field(default_factory=dict)
    phase: str = "joining"
    balls_done: int = 0
    batter_id: Optional[int] = None
    bowler_id: Optional[int] = None
    delivery: Optional[int] = None
    turn_id: int = 0
    pom_sent: bool = False
    queue_message_id: Optional[int] = None
    batter_prompt_id: Optional[int] = None
    over_runs: int = 0
    over_wickets: int = 0
    over_ball_scores: list = field(default_factory=list)
    over_bowler_id: Optional[int] = None
    over_batter_id: Optional[int] = None
    over_batter_ids: list = field(default_factory=list)
    over_wicket_ids: list = field(default_factory=list)
    over_summary_suppressed: bool = False
    last_bowler_id: Optional[int] = None
    overs_completed: int = 0
    queue_remaining: int = 50
    mode: str = "solo"
    hat_trick_bowler_id: Optional[int] = None
    wicket_streak: int = 0
    hat_tricks: dict = field(default_factory=dict)

@dataclass
class TeamMatch:
    chat_id: int
    host_id: int
    host_name: str
    code: str
    overs: int = 5
    teams: dict = field(default_factory=lambda: {"a": {}, "b": {}})
    captains: dict = field(default_factory=dict)
    vice_caps: dict = field(default_factory=dict)
    host_team: str = "a"
    phase: str = "joining"
    batting_team: str = "a"
    bowling_team: str = "b"
    innings: int = 1
    target: int = 0
    total: dict = field(default_factory=lambda: {"a": 0, "b": 0})
    wickets: dict = field(default_factory=lambda: {"a": 0, "b": 0})
    legal_balls: int = 0
    striker: Optional[int] = None
    non_striker: Optional[int] = None
    bowler: Optional[int] = None
    delivery: Optional[int] = None
    selected_openers: list = field(default_factory=list)
    batter_stats: dict = field(default_factory=dict)
    bowler_stats: dict = field(default_factory=dict)
    over_delivery_counts: dict = field(default_factory=dict)
    last_delivery: Optional[int] = None
    consecutive_delivery_count: int = 0
    live_message_id: Optional[int] = None
    live_photo: bool = True
    over_change_locked: bool = False
    match_started: bool = False
    last_update_ball: int = 0
    zero_streak: dict = field(default_factory=dict)
    toss_message_id: Optional[int] = None
    toss_call: Optional[str] = None
    overs_confirmed: bool = False
    team_turn_id: int = 0
    batting_prompt_id: Optional[int] = None
    awaiting_new_batter_at_non_striker: bool = False
    match_batter_stats: dict = field(default_factory=dict)
    match_bowler_stats: dict = field(default_factory=dict)
    innings_balls: dict = field(default_factory=dict)
    pom_sent: bool = False
    match_mode: str = "normal"
    powerplay_announced_over: int = 0
    innings_scores: list = field(default_factory=list)
    first_innings_side: Optional[str] = None
    test_wicket_streak: int = 0
    test_hat_trick_bowler: Optional[int] = None
    hat_trick_bowler: Optional[int] = None
    wicket_streak: int = 0
    hat_tricks: dict = field(default_factory=dict)

def esc(value):
    return html.escape(str(value or ""), quote=False)

def mention(user_id, name):
    return f'<a href="tg://user?id={user_id}">{esc(name)}</a>'

def is_host(match, user_id):
    return user_id == match.host_id or user_id == OWNER_ID or user_id in SUDOS

def get_match(update):
    chat = update.effective_chat
    return MATCHES.get(chat.id) if chat else None

def player_mention(player):
    if player.user_id == BOT_PLAYER_ID:
        return f"<b>{esc(player.name)}</b> 🤖"
    return mention(player.user_id, player.name)

def chat_message_link(chat_id, message_id):
    raw = str(chat_id)
    if raw.startswith("-100"):
        return f"https://t.me/c/{raw[4:]}/{message_id}"
    return f"https://t.me/c/{raw.lstrip('-')}/{message_id}"

async def send_media(bot, chat_id, key, caption, reply_markup=None, reply_to_message_id=None):
    """Send the globally configured photo/video/GIF, or bold text fallback."""
    file_id = _media_item(key)
    if not file_id:
        return await bot.send_message(chat_id, caption, parse_mode="HTML", reply_markup=reply_markup,
                                      reply_to_message_id=reply_to_message_id)
    try:
        kind = file_id.get("kind", "photo") if isinstance(file_id, dict) else "photo"
        fid = file_id.get("file_id") if isinstance(file_id, dict) else file_id
        if kind == "video":
            return await bot.send_video(chat_id, fid, caption=caption, parse_mode="HTML", reply_markup=reply_markup,
                                         reply_to_message_id=reply_to_message_id)
        elif kind == "animation":
            return await bot.send_animation(chat_id, fid, caption=caption, parse_mode="HTML", reply_markup=reply_markup,
                                             reply_to_message_id=reply_to_message_id)
        else:
            return await bot.send_photo(chat_id, fid, caption=caption, parse_mode="HTML", reply_markup=reply_markup,
                                        reply_to_message_id=reply_to_message_id)
    except Exception:
        log.exception("Media send failed for key %s", key)
        return await bot.send_message(chat_id, caption, parse_mode="HTML",
                                      reply_to_message_id=reply_to_message_id)

async def check_batting_milestone(match, player, previous_runs, context):
    """Announce each 50/100 milestone once when a batter crosses it."""
    for milestone, key, title, line in (
        (50, "50", "HALF-CENTURY!", "WHAT A BRILLIANT HALF-CENTURY!"),
        (100, "100", "CENTURY!", "A MAGNIFICENT HUNDRED!"),
    ):
        if previous_runs < milestone <= player.runs:
            await send_media(
                context.bot, match.chat_id, key,
                f"🏏 <b>{title}</b> 🏏\n\n"
                f"🌟 {player_mention(player)} has reached <b>{milestone} RUNS</b>!\n"
                f"🔥 <b>{line}</b>\n\n"
                f"📊 Score: <b>{player.runs} ({player.balls_faced})</b>"
            )


async def check_team_batting_milestone(tm, user, batter_stats, previous_runs, context):
    """Use the same 50/100 announcements and media keys as Solo Mode."""
    for milestone, key, title, line in (
        (50, "50", "HALF-CENTURY!", "WHAT A BRILLIANT HALF-CENTURY!"),
        (100, "100", "CENTURY!", "A MAGNIFICENT HUNDRED!"),
    ):
        if previous_runs < milestone <= batter_stats.get("runs", 0):
            await send_media(
                context.bot, tm.chat_id, key,
                f"🏏 <b>{title}</b> 🏏\n\n"
                f"🌟 {mention(user.id, user.full_name)} has reached <b>{milestone} RUNS</b>!\n"
                f"🔥 <b>{line}</b>\n\n"
                f"📊 Score: <b>{batter_stats.get('runs', 0)} ({batter_stats.get('balls', 0)})</b>"
            )

async def safe_delete(bot, chat_id, message_id):
    try:
        await bot.delete_message(chat_id, message_id)
    except Exception:
        pass

async def delete_reminder_job(context):
    data = context.job.data
    await safe_delete(context.bot, data["chat_id"], data["message_id"])

async def send_timed_reminder(context, chat_id, text):
    try:
        msg = await context.bot.send_message(chat_id, f"<b>{text}</b>", parse_mode="HTML")
        context.job_queue.run_once(
            delete_reminder_job,
            15,
            data={"chat_id": chat_id, "message_id": msg.message_id},
            name=f"delete-reminder-{chat_id}-{msg.message_id}"
        )
    except Exception:
        log.exception("Could not send reminder")

def cancel_match_jobs(context, chat_id):
    for job in context.job_queue.jobs():
        if job.name and job.name.startswith(f"spidey-{chat_id}-"):
            job.schedule_removal()

def _font(size, bold=True):
    candidates = [
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf" if bold else "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "/usr/share/fonts/truetype/liberation2/LiberationSans-Bold.ttf" if bold else "/usr/share/fonts/truetype/liberation2/LiberationSans-Regular.ttf",
    ]
    for name in candidates:
        try:
            return ImageFont.truetype(name, size)
        except OSError:
            pass
    return ImageFont.load_default()


# Scorecard typography. Font assets live beside main.py in ./fonts so the same
# rendering is used on FadeHost instead of relying on system-installed fonts.
_SCORECARD_FONT_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fonts")
_SCORECARD_FONT_FILES = {
    "name": ("Inter-ExtraBold.otf", "NotoSans-Bold.ttf"),
    # Roboto Condensed / Oswald are used when supplied; Noto Sans Condensed and
    # Inter ExtraBold are bundled visual fallbacks for lean deployments.
    "stats": ("RobotoCondensed-Bold.ttf", "NotoSans-CondensedBold.ttf"),
    "heading": ("Oswald-Bold.ttf", "Inter-ExtraBold.otf"),
    "regular": ("NotoSans-Regular.ttf",),
    "bold": ("NotoSans-Bold.ttf",),
}
_SCORECARD_FONT_CACHE = {}
_SCORECARD_UNICODE_FILES = (
    "NotoSansMath-Regular.ttf", "NotoSansCJK-Regular.ttc",
    "NotoSansMongolian-Regular.ttf", "NotoSansOldPersian-Regular.ttf",
    "NotoSansInscriptionalPahlavi-Regular.ttf", "NotoSansBatak-Regular.ttf",
    "NotoSansTaiLe-Regular.ttf", "NotoSansSymbols2-Regular.ttf",
    "NotoSans-Regular.ttf", "NotoSans-Bold.ttf",
)

def _cached_scorecard_font(path, size):
    key = (path, size)
    if key not in _SCORECARD_FONT_CACHE:
        _SCORECARD_FONT_CACHE[key] = ImageFont.truetype(path, size)
    return _SCORECARD_FONT_CACHE[key]

def _load_scorecard_font(size, family="name"):
    for filename in _SCORECARD_FONT_FILES.get(family, ("NotoSans-Regular.ttf",)):
        path = os.path.join(_SCORECARD_FONT_DIR, filename)
        if os.path.isfile(path):
            try:
                return _cached_scorecard_font(path, size)
            except OSError:
                pass
    return _font(size, bold=(family != "regular"))

def _scorecard_unicode_font_for_char(ch, size, primary):
    cp = ord(ch)
    # Select script-specific Noto fallback fonts for characters missing from
    # Inter/condensed Latin fonts (mathematical alphabets, fullwidth names, etc.).
    if 0x1D400 <= cp <= 0x1D7FF:
        preferred = "NotoSansMath-Regular.ttf"
    elif (0x2E80 <= cp <= 0x9FFF) or (0xF900 <= cp <= 0xFAFF) or (0xFF00 <= cp <= 0xFFEF):
        preferred = "NotoSansCJK-Regular.ttc"
    elif 0x1800 <= cp <= 0x18AF:
        preferred = "NotoSansMongolian-Regular.ttf"
    elif 0x103A0 <= cp <= 0x103DF:
        preferred = "NotoSansOldPersian-Regular.ttf"
    elif 0x10B60 <= cp <= 0x10B7F:
        preferred = "NotoSansInscriptionalPahlavi-Regular.ttf"
    elif 0x1BC0 <= cp <= 0x1BFF:
        preferred = "NotoSansBatak-Regular.ttf"
    elif 0x1950 <= cp <= 0x19DF:
        preferred = "NotoSansTaiLe-Regular.ttf"
    elif 0x1F000 <= cp <= 0x1FAFF or 0x2600 <= cp <= 0x27BF:
        preferred = "NotoSansSymbols2-Regular.ttf"
    else:
        preferred = "NotoSans-Regular.ttf"
    candidates = (preferred,) + tuple(x for x in _SCORECARD_UNICODE_FILES if x != preferred)
    for filename in candidates:
        path = os.path.join(_SCORECARD_FONT_DIR, filename)
        if not os.path.isfile(path):
            continue
        try:
            return _cached_scorecard_font(path, size)
        except OSError:
            continue
    return primary

def _draw_scorecard_text(draw, xy, text, font, fill, anchor=None):
    """Draw text in font runs, switching to Noto fallback for unsupported scripts."""
    text = str(text)
    x, y = xy
    runs = []
    current_font = None
    current_text = []
    for ch in text:
        chosen = font
        cp = ord(ch)
        if (0x1D400 <= cp <= 0x1D7FF or 0x2E80 <= cp <= 0x9FFF
                or 0xF900 <= cp <= 0xFAFF or 0xFF00 <= cp <= 0xFFEF
                or 0x1800 <= cp <= 0x18AF or 0x103A0 <= cp <= 0x103DF
                or 0x10B60 <= cp <= 0x10B7F or 0x1BC0 <= cp <= 0x1BFF
                or 0x1950 <= cp <= 0x19DF or 0x1F000 <= cp <= 0x1FAFF
                or 0x2600 <= cp <= 0x27BF or cp > 0x024F):
            chosen = _scorecard_unicode_font_for_char(ch, getattr(font, "size", 24), font)
        if current_font is not None and chosen is not current_font:
            runs.append((current_font, "".join(current_text)))
            current_text = []
        current_font = chosen
        current_text.append(ch)
    if current_text:
        runs.append((current_font, "".join(current_text)))
    for run_font, run_text in runs:
        kwargs = {"font": run_font, "fill": fill}
        if anchor:
            kwargs["anchor"] = anchor
        draw.text((x, y), run_text, **kwargs)
        try:
            x += draw.textlength(run_text, font=run_font)
        except Exception:
            x += run_font.getlength(run_text)

def make_lobby_image():
    """Return the untouched SOLO lobby template; never redraw dynamic values."""
    try:
        with open(LOBBY_TEMPLATE, "rb") as source:
            data = io.BytesIO(source.read())
    except OSError:
        data = io.BytesIO()
    data.seek(0)
    data.name = "spidey_solo_lobby.png"
    return data

def lobby_caption(match, remaining):
    return (
        "🏏 <b>SOLO MATCH — JOINING LOBBY</b>\n\n"
        "⚡ A new cricket battle is waiting for you!\n\n"
        f"👥 Players Joined: {len(match.players)}\n"
        f"⏳ Time Remaining: {remaining}s\n\n"
        "➕  /joinsolo — Join the match\n"
        "➖  /leavesolo — Leave the match\n"
        "👥  /teams — View joined players\n"
        "🚀  /forcestart — Start the match early (Host only)\n\n"
        "🔥 Join before the countdown ends!\n"
        "🏆 Get ready for the ultimate SOLO showdown!"
    )

async def refresh_lobby_message(context, match):
    """Update only the caption; the lobby banner is uploaded once and stays static."""
    if not match.queue_message_id or match.phase != "joining":
        return
    try:
        await context.bot.edit_message_caption(
            chat_id=match.chat_id,
            message_id=match.queue_message_id,
            caption=lobby_caption(match, match.queue_remaining),
            parse_mode="HTML"
        )
    except Exception:
        log.exception("Could not refresh SOLO lobby caption")


def make_pom_image(player, batting, bowling, profile_bytes=None):
    """Create POTM artwork with the winner's rectangular profile crop and live stats."""
    try:
        img = Image.open(POM_TEMPLATE).convert("RGB")
    except OSError:
        img = Image.new("RGB", (1536, 1024), (250, 250, 250))
    d = ImageDraw.Draw(img)
    # Replace the circular sample portrait with the requested rounded-rectangle crop.
    frame = (850, 82, 1300, 520)
    d.rounded_rectangle(frame, radius=54, fill=(255, 255, 255), outline=(205, 0, 35), width=13)
    if profile_bytes:
        try:
            photo = Image.open(io.BytesIO(profile_bytes)).convert("RGB")
            x1, y1, x2, y2 = frame[0]+15, frame[1]+15, frame[2]-15, frame[3]-15
            tw, th = x2-x1, y2-y1
            scale = max(tw/photo.width, th/photo.height)
            nw, nh = int(photo.width*scale), int(photo.height*scale)
            photo = photo.resize((nw, nh), Image.Resampling.LANCZOS)
            left=(nw-tw)//2; top=(nh-th)//2
            photo=photo.crop((left, top, left+tw, top+th))
            mask=Image.new("L", (tw, th), 0)
            ImageDraw.Draw(mask).rounded_rectangle((0,0,tw-1,th-1), radius=42, fill=255)
            img.paste(photo, (x1,y1), mask)
            d=ImageDraw.Draw(img)
            d.rounded_rectangle(frame, radius=54, outline=(205,0,35), width=13)
        except Exception:
            pass
    # Name plate sits below the portrait (no overlap) and auto-fits its width.
    name_box = (850, 530, 1315, 615)
    d.rounded_rectangle(name_box, radius=28, fill=(205, 0, 35), outline=(255,255,255), width=5)
    name = str(player.name or "Player")
    max_width = name_box[2] - name_box[0] - 36
    name_font = _font(42, True)
    while name_font.size > 18 and d.textbbox((0, 0), name, font=name_font)[2] > max_width:
        name_font = _font(name_font.size - 2, True)
    bbox = d.textbbox((0, 0), name, font=name_font)
    text_x = name_box[0] + (name_box[2] - name_box[0] - (bbox[2] - bbox[0])) // 2
    text_y = name_box[1] + (name_box[3] - name_box[1] - (bbox[3] - bbox[1])) // 2 - bbox[1]
    d.text((text_x, text_y), name, font=name_font, fill=(255,255,255))
    d.rounded_rectangle((55, 495, 805, 650), radius=34, fill=(255,255,255), outline=(220,35,65), width=5)
    d.text((100, 515), "BATTING", font=_font(27, True), fill=(20,20,24))
    d.text((100, 558), batting, font=_font(43, True), fill=(205,0,35))
    d.line((420, 520, 420, 625), fill=(210,20,50), width=5)
    d.text((465, 515), "BOWLING", font=_font(27, True), fill=(20,20,24))
    d.text((465, 558), bowling, font=_font(38, True), fill=(205,0,35))
    out=io.BytesIO(); img.save(out, "PNG", optimize=True); out.seek(0)
    out.name="spidey_player_of_match.png"
    return out

def add_bot_opponent(match):
    if len(match.players) == 1 and BOT_PLAYER_ID not in match.players:
        match.players[BOT_PLAYER_ID] = Player(
            user_id=BOT_PLAYER_ID, name=BOT_PLAYER_NAME,
            joined_order=max([p.joined_order for p in match.players.values()] + [0]) + 1
        )
        return True
    return False

async def lobby_update_job(context):
    data=context.job.data
    match=MATCHES.get(data["chat_id"])
    if not match or match.phase != "joining" or match.turn_id != data["token"]:
        return
    remaining=max(0, 50-data["elapsed"])
    match.queue_remaining=remaining
    await refresh_lobby_message(context, match)


def schedule_countdown(context, match, phase):
    """Schedule 50-second turns; SOLO queue updates caption only."""
    chat_id = match.chat_id
    match.turn_id += 1
    token = match.turn_id
    if phase == "joining":
        match.queue_remaining = 50
        for elapsed in (10, 20, 30, 40, 50):
            context.job_queue.run_once(
                lobby_update_job, elapsed,
                data={"chat_id": chat_id, "token": token, "elapsed": elapsed},
                name=f"spidey-{chat_id}-lobby-{token}-{elapsed}"
            )
    else:
        for remaining in (30, 15, 5):
            context.job_queue.run_once(
                reminder_job, 50 - remaining,
                data={"chat_id": chat_id, "token": token, "remaining": remaining, "phase": phase},
                name=f"spidey-{chat_id}-rem-{token}-{remaining}"
            )
    context.job_queue.run_once(
        timeout_job, 50,
        data={"chat_id": chat_id, "token": token, "phase": phase},
        name=f"spidey-{chat_id}-timeout-{token}"
    )
    return token

async def reminder_job(context):
    data = context.job.data
    match = MATCHES.get(data["chat_id"])
    if not match or match.turn_id != data["token"] or match.phase != data["phase"]:
        return
    remaining = data["remaining"]
    if data["phase"] == "joining":
        text = f"⏳ <b>{remaining} seconds left to join SOLO!</b>"
    elif data["phase"] == "bowler":
        bowler = match.players.get(match.bowler_id)
        who = player_mention(bowler) if bowler else "Bowler"
        text = f"🥎 {who}, <b>{remaining} seconds left to deliver your ball!</b>"
    else:
        batter = match.players.get(match.batter_id)
        who = player_mention(batter) if batter else "Batter"
        text = f"🏏 {who}, <b>{remaining} seconds left to play your shot!</b>"
    await send_timed_reminder(context, match.chat_id, text)

async def timeout_job(context):
    data = context.job.data
    match = MATCHES.get(data["chat_id"])
    if not match or match.turn_id != data["token"] or match.phase != data["phase"]:
        return
    if data["phase"] == "joining":
        await start_match(match, context)
    elif data["phase"] == "bowler":
        await handle_bowler_timeout(match, context)
    elif data["phase"] == "batter":
        await handle_batter_timeout(match, context)

async def edit_setup_message(query, text, reply_markup=None, parse_mode="HTML"):
    """Edit a setup menu whether its original message is text or StartCricket media."""
    msg = query.message
    has_media = bool(msg and (msg.photo or msg.video or msg.animation or msg.document))
    if has_media:
        # Telegram media captions are limited to 1024 characters.
        if len(text) <= 1024:
            return await query.edit_message_caption(
                caption=text, parse_mode=parse_mode, reply_markup=reply_markup
            )
        # Long setup screens cannot fit in a media caption; replace the media menu.
        sent = await query.get_bot().send_message(
            chat_id=msg.chat_id, text=text, parse_mode=parse_mode,
            reply_markup=reply_markup
        )
        try:
            await msg.delete()
        except Exception:
            log.exception("Could not remove previous setup media message")
        return sent
    return await query.edit_message_text(
        text=text, parse_mode=parse_mode, reply_markup=reply_markup
    )


async def start_1v1_game(chat_id, challenger, opponent, context, spell=6):
    match = Match(chat_id=chat_id, host_id=challenger.id, host_name=challenger.full_name,
        spell_balls=spell, code=f"{chat_id}-1v1-{challenger.id}-{opponent.id}", mode="1v1")
    match.phase = "live"
    match.players[challenger.id] = Player(challenger.id, challenger.full_name, challenger.username, joined_order=1)
    match.players[opponent.id] = Player(opponent.id, opponent.full_name, opponent.username, joined_order=2)
    MATCHES[chat_id] = match
    match.batter_id, match.bowler_id = challenger.id, opponent.id
    match.over_batter_id, match.over_bowler_id = challenger.id, opponent.id
    match.last_bowler_id = opponent.id
    match.over_batter_ids = [challenger.id]
    await context.bot.send_message(chat_id,
        "⚔️ <b>1V1 ARENA — MATCH STARTED!</b>\n\n"
        f"🏏 {mention(challenger.id, challenger.full_name)} vs {mention(opponent.id, opponent.full_name)}\n"
        "🔥 No toss. The challenger takes the first batting turn!", parse_mode="HTML")
    await begin_ball(match, context)

async def onevone_timeout(context):
    data=context.job.data; chat_id=data["chat_id"]; code=data["code"]
    pending=context.application.bot_data.get(f"1v1:{chat_id}")
    if not pending or pending.get("code") != code: return
    context.application.bot_data.pop(f"1v1:{chat_id}",None)
    try: await context.bot.edit_message_text("⌛ <b>1v1 challenge expired.</b> No opponent joined within 2 minutes.", chat_id=chat_id, message_id=data["message_id"], parse_mode="HTML")
    except Exception: pass

async def onevone(update, context):
    if update.effective_chat.type not in (ChatType.GROUP, ChatType.SUPERGROUP):
        await update.message.reply_text("⚠️ Use /1v1 in a group chat."); return
    chat_id=update.effective_chat.id
    if (MATCHES.get(chat_id) and MATCHES[chat_id].phase!="finished") or (TEAM_MATCHES.get(chat_id) and TEAM_MATCHES[chat_id].phase!="finished") or context.application.bot_data.get(f"1v1:{chat_id}"):
        await update.message.reply_text("⚠️ One match is already active in this group."); return
    challenger=update.effective_user
    opponent=None
    target_name = None
    if update.message.reply_to_message:
        if not update.message.reply_to_message.from_user:
            await update.message.reply_text("⚠️ Reply to an individual user's message, not a channel or anonymous post."); return
        opponent = update.message.reply_to_message.from_user
        target_name = opponent.full_name
    elif context.args:
        target=context.args[0].lstrip("@")
        try:
            opponent=await context.bot.get_chat("@"+target)
            target_name = getattr(opponent, "full_name", None) or target
        except Exception:
            await update.message.reply_text("❌ I couldn't find that user. Ask them to message the bot first, or reply to their message with /1v1."); return
    if opponent is not None:
        if getattr(opponent, "type", "private") != "private" or opponent.id==challenger.id or getattr(opponent, "is_bot", False):
            await update.message.reply_text("⚠️ Reply to a human user's message or choose another human player."); return
        opponent_name = target_name or getattr(opponent, "full_name", None) or "Player"
        caption=(f"⚔️ <b>{mention(challenger.id,challenger.full_name)} has challenged {mention(opponent.id,opponent_name)} to a 1v1!</b>\n\n"
            "⏳ This challenge expires in 02:00 if not accepted.")
        kb=InlineKeyboardMarkup([[InlineKeyboardButton("⚔️ ACCEPT CHALLENGE",callback_data=f"onevone:accept:{chat_id}:{challenger.id}:{opponent.id}")],
            [InlineKeyboardButton("❌ DECLINE",callback_data=f"onevone:decline:{chat_id}:{challenger.id}:{opponent.id}")]])
    else:
        caption=(f"⚔️ <b>{mention(challenger.id,challenger.full_name)} is calling out a challenger in the 1v1 arena!</b>\n\n"
            "👆 Tap below to claim the opponent spot. First player to join gets the challenge!\n"
            "⏳ Challenge expires in 02:00.")
        kb=InlineKeyboardMarkup([[InlineKeyboardButton("⚔️ TAP TO JOIN",callback_data=f"onevone:join:{chat_id}:{challenger.id}:0")]])
    msg=await update.message.reply_text(caption,parse_mode="HTML",reply_markup=kb)
    code=f"{chat_id}:{msg.message_id}:{challenger.id}"
    context.application.bot_data[f"1v1:{chat_id}"]={"code":code,"challenger":challenger,"opponent":opponent,"message_id":msg.message_id}
    context.job_queue.run_once(onevone_timeout,120,data={"chat_id":chat_id,"code":code,"message_id":msg.message_id},name=f"onevone-{chat_id}-{msg.message_id}")

async def onevone_callback(update, context):
    q=update.callback_query
    try: _,action,chat_text,challenger_text,opponent_text=q.data.split(":",4); chat_id=int(chat_text); challenger_id=int(challenger_text); opponent_id=int(opponent_text)
    except Exception: await q.answer("Invalid challenge.",show_alert=True); return
    pending=context.application.bot_data.get(f"1v1:{chat_id}")
    if not pending or pending.get("message_id")!=q.message.message_id:
        await q.answer("This challenge has expired.",show_alert=True); return
    if action=="decline":
        if q.from_user.id!=opponent_id: await q.answer("Only the challenged player can decline.",show_alert=True); return
        context.application.bot_data.pop(f"1v1:{chat_id}",None)
        await q.answer("Challenge declined."); await q.edit_message_text("❌ <b>1v1 challenge declined.</b>",parse_mode="HTML"); return
    if q.from_user.id==challenger_id: await q.answer("You cannot join your own challenge.",show_alert=True); return
    if opponent_id and q.from_user.id!=opponent_id: await q.answer("This challenge is for the tagged player.",show_alert=True); return
    if action not in {"join","accept"}: await q.answer("Invalid action.",show_alert=True); return
    context.application.bot_data.pop(f"1v1:{chat_id}",None)
    await q.answer("Opponent accepted!")
    try: await q.edit_message_text(f"⚔️ <b>1v1 accepted!</b>\n\n{mention(challenger_id,pending['challenger'].full_name)} vs {mention(q.from_user.id,q.from_user.full_name)}\n🏏 Starting the match...",parse_mode="HTML")
    except Exception: pass
    await start_1v1_game(chat_id,pending["challenger"],q.from_user,context)


async def startcricket(update: Update, context: ContextTypes.DEFAULT_TYPE):
    fixture = _tour_fixture(update.effective_chat.id)
    if fixture:
        from datetime import datetime
        try: dt = datetime.fromisoformat(fixture["scheduled_at"])
        except ValueError: dt = datetime.now(ZoneInfo("Asia/Kolkata"))
        now = datetime.now(ZoneInfo("Asia/Kolkata"))
        if dt - timedelta(minutes=5) <= now <= dt + timedelta(hours=4):
            await update.effective_message.reply_text("🔒 Tournament fixture is active in this venue. Regular /startcricket is locked.")
            return
    if update.effective_chat.type not in (ChatType.GROUP, ChatType.SUPERGROUP):
        await update.message.reply_text("<b>/startcricket works only in a group.</b>", parse_mode="HTML")
        return
    chat_id = update.effective_chat.id
    old = MATCHES.get(chat_id)
    team_old = TEAM_MATCHES.get(chat_id)
    if (old and old.phase != "finished") or (team_old and team_old.phase != "finished") or context.application.bot_data.get(f"1v1:{chat_id}"):
        await update.message.reply_text("<b>A match is already active in this group.</b>", parse_mode="HTML")
        return
    user = update.effective_user
    keyboard = [[InlineKeyboardButton("🏏 SOLO MODE", callback_data=f"mode:solo:{user.id}"),
                 InlineKeyboardButton("👥 TEAM MODE", callback_data=f"mode:team:{user.id}")],
                [InlineKeyboardButton("🔨 AUCTION", callback_data="auction:setup")],
                [InlineKeyboardButton("❌ CANCEL", callback_data="mode:cancel:" + str(user.id))]]
    welcome = ("🕷 <b>SPIDEY CRICKET BOT</b> 🕷\n\n"
               "🏏 The pitch is ready, the players are set, and the battle is about to begin!\n\n"
               "⚔️ Choose your game mode to enter the field:")
    # Keep only the latest setup menu in this group. Send the new menu first,
    # then remove the previously tracked menu so a failed send does not erase it.
    previous_menu_id = STARTCRICKET_MENUS.get(chat_id)
    new_menu = await send_media(
        context.bot, chat_id, "StartCricket", welcome,
        reply_markup=InlineKeyboardMarkup(keyboard)
    )
    STARTCRICKET_MENUS[chat_id] = new_menu.message_id
    if previous_menu_id and previous_menu_id != new_menu.message_id:
        await safe_delete(context.bot, chat_id, previous_menu_id)

async def mode_callback(update, context):
    q = update.callback_query
    try:
        _, mode, owner = q.data.split(":", 2)
    except ValueError:
        await q.answer("Invalid menu action.", show_alert=True)
        return

    if mode == "cancel":
        await q.answer("Menu closed.")
        try:
            await q.message.delete()
        except Exception:
            log.exception("Could not delete cancelled setup menu")
        if STARTCRICKET_MENUS.get(q.message.chat_id) == q.message.message_id:
            STARTCRICKET_MENUS.pop(q.message.chat_id, None)
        return

    if mode not in {"solo", "team"}:
        await q.answer("Invalid game mode.", show_alert=True)
        return
    if q.from_user.id != int(owner) and q.from_user.id != OWNER_ID:
        await q.answer("Only the person who started setup can choose.", show_alert=True)
        return

    if mode == "team":
        kb = [
            [InlineKeyboardButton("⚪ NORMAL", callback_data=f"teammode:normal:{owner}"), InlineKeyboardButton("📜 TEST", callback_data=f"teammode:test:{owner}")],
            [InlineKeyboardButton("⚡ POWERPLAY", callback_data=f"teammode:powerplay:{owner}"), InlineKeyboardButton("⬅️ BACK MENU", callback_data=f"teammode:back:{owner}")],
        ]
        caption = "👥 <b>TEAM MODE — CHOOSE MATCH FORMAT</b>\n\nSelect the rules for your team match:"
    else:
        kb = [[
            InlineKeyboardButton("🏏 3 BALL SPELL", callback_data=f"spell:3:{q.from_user.id}"),
            InlineKeyboardButton("🏏 6 BALL SPELL", callback_data=f"spell:6:{q.from_user.id}"),
        ]]
        caption = "🏏 <b>SOLO MATCH SETUP</b>\n\nChoose over length:"

    # The StartCricket item is often a photo/video. Edit its caption in place;
    # edit_setup_message also handles a text fallback if no media was configured.
    try:
        await edit_setup_message(q, caption, reply_markup=InlineKeyboardMarkup(kb))
    except Exception:
        log.exception("Could not update StartCricket mode menu")
        await q.answer("Could not open this menu. Please run /startcricket again.", show_alert=True)
        return
    await q.answer()
    STARTCRICKET_MENUS[q.message.chat_id] = q.message.message_id

async def team_mode_callback(update, context):
    q = update.callback_query
    try:
        _, mode, owner = q.data.split(":", 2)
        owner_id = int(owner)
    except Exception:
        await q.answer("Invalid mode selection.", show_alert=True); return
    if q.from_user.id not in (owner_id, OWNER_ID):
        await q.answer("Only the person who started setup can choose.", show_alert=True); return
    if mode == "back":
        kb = InlineKeyboardMarkup([[InlineKeyboardButton("🏏 SOLO MODE", callback_data=f"mode:solo:{owner_id}"), InlineKeyboardButton("👥 TEAM MODE", callback_data=f"mode:team:{owner_id}")], [InlineKeyboardButton("❌ CANCEL", callback_data=f"mode:cancel:{owner_id}")]])
        await edit_setup_message(q, "🕷 <b>SPIDEY CRICKET</b>\n\nChoose your game mode:", reply_markup=kb)
        await q.answer(); return
    if mode not in {"normal", "test", "powerplay"}:
        await q.answer("Invalid match format.", show_alert=True); return
    chat_id = q.message.chat_id
    old = TEAM_MATCHES.get(chat_id); solo_old = MATCHES.get(chat_id)
    if (old and old.phase != "finished") or (solo_old and solo_old.phase != "finished"):
        await q.answer("A match is already active in this group.", show_alert=True); return
    # Store the selected format on the setup message until the host claims it.
    context.application.bot_data[f"team_setup_mode:{chat_id}:{q.message.message_id}"] = mode
    labels = {"normal":"NORMAL MODE", "test":"TEST MODE", "powerplay":"POWERPLAY MODE"}
    kb = [[InlineKeyboardButton("👑 CLAIM HOST", callback_data=f"teamhost:claim:{mode}")], [InlineKeyboardButton("🏠 BACK TO MODES", callback_data=f"mode:team:{owner_id}")]]
    caption = (f"👑 <b>TEAM MODE : HOST SELECTION</b>\n\n🏏 <b>{labels[mode]}</b>\n\n"
               "Every match needs a Host to manage the game, set the overs and control match proceedings.\n\n"
               "Tap below to claim the Host position. The first player to claim it becomes the Host!")
    await edit_setup_message(q, caption, reply_markup=InlineKeyboardMarkup(kb))
    await q.answer(f"{labels[mode]} selected!")

async def team_host_callback(update, context):
    q = update.callback_query
    if q.data == "teamhost:menu":
        pending_tm = TEAM_MATCHES.get(q.message.chat_id)
        if pending_tm and pending_tm.phase == "host_lobby":
            TEAM_MATCHES.pop(q.message.chat_id, None)
        kb = InlineKeyboardMarkup([[
            InlineKeyboardButton("🏏 SOLO MODE", callback_data=f"mode:solo:{q.from_user.id}"),
            InlineKeyboardButton("👥 TEAM MODE", callback_data=f"mode:team:{q.from_user.id}"),
        ]])
        try:
            await edit_setup_message(q, "🏏 <b>SPIDEY CRICKET</b>\n\nChoose match mode:", reply_markup=kb)
            await q.answer()
        except Exception:
            log.exception("Could not return to mode-selection menu")
            await q.answer("Could not open the menu. Run /startcricket again.", show_alert=True)
        return

    chat_id = q.message.chat_id
    selected_mode = "normal"
    if len(q.data.split(":")) > 2:
        selected_mode = q.data.split(":", 2)[2]
    old = TEAM_MATCHES.get(chat_id)
    solo_old = MATCHES.get(chat_id)
    if (old and old.phase != "finished") or (solo_old and solo_old.phase != "finished"):
        await q.answer("A match is already active in this group.", show_alert=True)
        return

    tm = TeamMatch(
        chat_id, q.from_user.id, q.from_user.full_name,
        f"{chat_id}-{q.from_user.id}-{q.message.message_id}"
    )
    tm.phase = "host_lobby"
    tm.match_mode = selected_mode if selected_mode in {"normal", "test", "powerplay"} else "normal"
    TEAM_MATCHES[chat_id] = tm
    kb = [
        [InlineKeyboardButton("🏏 CREATE TEAMS", callback_data=f"teamhost:create:{tm.code}")],
        [InlineKeyboardButton("❌ CANCEL MATCH", callback_data=f"teamend:ask:{chat_id}:{tm.code}")],
        [InlineKeyboardButton("🏠 BACK TO MENU", callback_data="teamhost:menu")],
    ]
    text = (
        f"👑 <b>LOBBY HOST: — {mention(q.from_user.id, q.from_user.full_name)}</b>\n\n"
        f"🏏 <b>{tm.match_mode.upper()} MODE</b>\n\nReady to set up your team match?\n\n"
        "Tap below to open the team registration slots!"
    )
    try:
        await edit_setup_message(q, text, reply_markup=InlineKeyboardMarkup(kb))
        await q.answer("Host claimed!")
    except Exception:
        TEAM_MATCHES.pop(chat_id, None)
        log.exception("Could not open Team host lobby")
        await q.answer("Could not open Host Selection. Please run /startcricket again.", show_alert=True)

async def team_create_callback(update, context):
    q = update.callback_query
    try:
        _, action, code = q.data.split(":", 2)
    except ValueError:
        await q.answer("Invalid registration action.", show_alert=True)
        return
    tm = TEAM_MATCHES.get(q.message.chat_id)
    if not tm or tm.code != code or tm.phase != "host_lobby":
        await q.answer("This lobby has expired.", show_alert=True)
        return
    if q.from_user.id != tm.host_id:
        await q.answer("Only the Host can create teams.", show_alert=True)
        return
    tm.phase = "joining"
    try:
        registration_msg = await edit_setup_message(q, team_registration_text(tm))
        tm.registration_message_id = registration_msg.message_id
        await q.answer("Registration opened!")
    except Exception:
        tm.phase = "host_lobby"
        log.exception("Could not open Team registration screen")
        await q.answer("Could not open registration. Please try again.", show_alert=True)

async def team_overs_callback(update, context):
    q = update.callback_query
    await q.answer()
    try: _, overs, code = q.data.split(":", 2)
    except ValueError: return
    tm = TEAM_MATCHES.get(q.message.chat_id)
    if not tm or tm.code != code or tm.phase != "overs":
        await q.answer("Overs selection expired.", show_alert=True); return
    if q.from_user.id != tm.host_id:
        await q.answer("Only the Host can confirm overs.", show_alert=True); return
    tm.overs = int(overs); tm.overs_confirmed = True
    if getattr(tm, "registration_message_id", None):
        await safe_delete(context.bot, tm.chat_id, tm.registration_message_id)
    await open_team_captain_selection(tm, context, q.message.chat_id, edit_message=q.message)

async def open_team_captain_selection(tm, context, chat_id, edit_message=None):
    tm.phase = "captains"
    if len(tm.teams["a"]) == 1 and len(tm.teams["b"]) == 1:
        tm.captains["a"] = next(iter(tm.teams["a"]))
        tm.captains["b"] = next(iter(tm.teams["b"]))
        if edit_message:
            try: await edit_message.delete()
            except Exception: pass
        tm.captain_announcement_ids = {}
        for side, label in (("a", "🅰️ Team A"), ("b", "🅱️ Team B")):
            cap_id=tm.captains[side]
            announcement=await context.bot.send_message(chat_id, f"👑 <b>{label} Captain:</b> — {mention(cap_id, tm.teams[side][cap_id].full_name)}", parse_mode="HTML")
            tm.captain_announcement_ids[side]=announcement.message_id
        tm.phase = "toss_call"
        kb = InlineKeyboardMarkup([[InlineKeyboardButton("🪙 HEADS", callback_data=f"teamcall:heads:{tm.code}"), InlineKeyboardButton("🪙 TAILS", callback_data=f"teamcall:tails:{tm.code}")]])
        msg = await send_media(context.bot, chat_id, "toss", f"🪙 <b>THE TOSS IS ON!</b>\n\n🅱️ {mention(tm.captains['b'], tm.teams['b'][tm.captains['b']].full_name)}, it's your call!", reply_markup=kb)
        tm.toss_message_id = msg.message_id
        return
    def roster(side):
        return "\n".join(team_player_line(i,u) for i,u in enumerate(tm.teams[side].values(),1)) or "No players yet!"
    kb = [[InlineKeyboardButton("🧢 CAP A",callback_data=f"teamcap:a:{tm.code}"), InlineKeyboardButton("🧢 CAP B",callback_data=f"teamcap:b:{tm.code}")]]
    text = ("🧢 <b>CAPTAIN SELECTION</b>\n\nChoose a captain from your own team.\n\n"
            f"🅰️ Team A:\n{roster('a')}\n\n🅱️ Team B:\n{roster('b')}\n\n"
            "Both captains must lock their positions to proceed to the toss.")
    if edit_message:
        await edit_message.edit_text(text, parse_mode="HTML", reply_markup=InlineKeyboardMarkup(kb))
    else:
        await context.bot.send_message(chat_id, text, parse_mode="HTML", reply_markup=InlineKeyboardMarkup(kb))

def team_registration_text(tm):
    def roster(side):
        return "\n".join(team_player_line(i,u) for i,u in enumerate(tm.teams[side].values(),1)) or "   └ No players yet!"
    return (f"📋 <b>REGISTER TEAM SQUAD</b>\n\n👑 Host: — {mention(tm.host_id, tm.host_name)}\n🏏 Rules: {tm.match_mode.title()} Mode\n\n"
            f"🅰️ <b>TEAM A ({len(tm.teams['a'])} Players)</b>\n{roster('a')}\n\n"
            f"🅱️ <b>TEAM B ({len(tm.teams['b'])} Players)</b>\n{roster('b')}\n\n"
            "📥 Join your side using /joina or /joinb.\n\n🚀 Start the match using /startmatch")

async def teamstart(update, context):
    tm = TEAM_MATCHES.get(update.effective_chat.id)
    if not tm or tm.phase != "joining":
        await context.bot.send_message(update.effective_chat.id, "No Team Match registration is open."); return
    if update.effective_user.id != tm.host_id:
        await context.bot.send_message(update.effective_chat.id, "Only the Host can start this match."); return
    if not tm.teams["a"] or not tm.teams["b"]:
        await context.bot.send_message(update.effective_chat.id, "Both teams need at least one player. Use /joina and /joinb."); return
    tm.phase = "overs"
    tm.overs = 5
    kb = [[InlineKeyboardButton(f"{n}", callback_data=f"teamovers:{n}:{tm.code}") for n in (2,5,10)],
          [InlineKeyboardButton(f"{n}", callback_data=f"teamovers:{n}:{tm.code}") for n in (15,20,50)]]
    await context.bot.send_message(update.effective_chat.id, "🏏 <b>BOTH TEAMS ARE READY!</b>\n\n🎯 <b>CURRENT OVERS: 5</b>\n\n"
        f"👑 {mention(tm.host_id, tm.host_name)}, tap an option below to confirm the overs and proceed to Captain Selection.\n\n"
        "⚙️ Want custom overs? Use <code>/changeovers N</code> (1–100).",
        parse_mode="HTML", reply_markup=InlineKeyboardMarkup(kb))


async def spell_callback(update, context):
    query = update.callback_query
    if not query.message or query.message.chat.type not in (ChatType.GROUP, ChatType.SUPERGROUP):
        await query.answer("Use this setup in a group.", show_alert=True)
        return
    chat_id = query.message.chat_id
    old = MATCHES.get(chat_id)
    if old and old.phase != "finished":
        await query.answer("A match is already active.", show_alert=True)
        return
    try:
        _, spell_value, host_id_value = query.data.split(":", 2)
        spell = int(spell_value)
        if spell not in (3, 6):
            raise ValueError("Unsupported spell length")
    except (ValueError, TypeError):
        await query.answer("Invalid spell selection.", show_alert=True)
        return
    if query.from_user.id != int(host_id_value):
        await query.answer("Only the person who started setup can choose the spell.", show_alert=True)
        return

    user = query.from_user
    match = Match(
        chat_id=chat_id, host_id=user.id, host_name=user.full_name,
        spell_balls=spell, code=f"{chat_id}-{user.id}-{query.message.message_id}"
    )
    MATCHES[chat_id] = match
    try:
        await query.answer("Solo queue opened!")
        photo = await context.bot.send_photo(
            chat_id, photo=make_lobby_image(), caption=lobby_caption(match, 50), parse_mode="HTML"
        )
        match.queue_message_id = photo.message_id
        # Remove the setup media/text after the real queue card is safely sent.
        await safe_delete(context.bot, chat_id, query.message.message_id)
        if STARTCRICKET_MENUS.get(chat_id) == query.message.message_id:
            STARTCRICKET_MENUS.pop(chat_id, None)
        schedule_countdown(context, match, "joining")
    except Exception:
        MATCHES.pop(chat_id, None)
        log.exception("Could not open SOLO match queue")
        try:
            await context.bot.send_message(chat_id, "Could not open the SOLO queue. Please run /startcricket again.")
        except Exception:
            log.exception("Could not send SOLO queue error message")

async def joinsolo(update, context):
    match = get_match(update)
    user = update.effective_user
    if match and match.mode == "1v1":
        await update.message.reply_text("⚔️ This is a 1v1 match. Joining through /join or /joinsolo is disabled.", parse_mode="HTML")
        return
    if not match or match.phase != "joining":
        if match and match.phase in {"live", "bowler", "batter"}:
            await create_join_request(update, context, match, rejoin=False)
        else:
            await update.message.reply_text("<b>There is no open SOLO queue.</b>", parse_mode="HTML")
        return
    if user.id in match.players:
        await update.message.reply_text("🙌 You are already in the SOLO queue! No need to join again.", parse_mode="HTML")
        return
    match.players[user.id] = Player(
        user_id=user.id, name=user.full_name, username=user.username,
        joined_order=max([p.joined_order for p in match.players.values()] + [0]) + 1
    )
    total = len(match.players)
    await update.message.reply_text(
        f"🏏 <b>{mention(user.id, user.full_name)} just joined SOLO! Total Players: {total}</b>",
        parse_mode="HTML"
    )
    await refresh_lobby_message(context, match)

async def join_command(update, context):
    """Alias: /join joins the opening queue or requests mid-match entry."""
    await joinsolo(update, context)


async def addsolo(update, context):
    match = get_match(update)
    if not match or match.mode != "solo" or match.phase != "joining":
        await update.message.reply_text("⚠️ /addsolo is available only while a SOLO queue is open.")
        return
    if not is_host(match, update.effective_user.id):
        await update.message.reply_text("🛡️ Only the SOLO host can add a player.")
        return
    target = update.message.reply_to_message.from_user if update.message.reply_to_message else None
    if not target:
        await update.message.reply_text("Reply to a player's message with /addsolo.")
        return
    if target.is_bot or target.id in match.players:
        await update.message.reply_text("⚠️ This player is already in the queue or cannot be added.")
        return
    match.players[target.id] = Player(user_id=target.id, name=target.full_name, username=target.username,
        joined_order=max([p.joined_order for p in match.players.values()] + [0]) + 1)
    total = len(match.players)
    await update.message.reply_text(f"✅ {mention(target.id, target.full_name)} added to the SOLO queue!\n👥 Total Players: {total}", parse_mode="HTML")
    await refresh_lobby_message(context, match)


async def leavesolo(update, context):
    match = get_match(update)
    uid = update.effective_user.id
    if not match or match.phase != "joining" or uid not in match.players:
        await update.message.reply_text("<b>You are not in an open SOLO queue.</b>", parse_mode="HTML")
        return
    match.players.pop(uid, None)
    await update.message.reply_text("<b>👋 You left the SOLO queue.</b>", parse_mode="HTML")
    await refresh_lobby_message(context, match)

async def teams(update, context):
    # Never show stale lineups from a match that has already finished.
    chat_id = update.effective_chat.id
    tm = TEAM_MATCHES.get(chat_id)
    if tm and tm.phase != "finished":
        await update.message.reply_text(team_lineup_text(tm), parse_mode="HTML")
        return
    match = get_match(update)
    if not match or match.phase == "finished":
        await update.message.reply_text("<b>No active match found.</b>", parse_mode="HTML")
        return
    roster = list(match.players.values())
    if not roster:
        body = "<i>No players have joined yet.</i>"
    else:
        body = "\n".join(
            f"<b>{i}.</b> {player_mention(p)}"
            for i, p in enumerate(roster, 1)
        )
    await update.message.reply_text(
        f"👤 <b>SOLO LINE UP</b>\n\n{body}\n\n"
        f"👥 <b>Total Players: {len(roster)}</b>",
        parse_mode="HTML"
    )

async def forcestart(update, context):
    match = get_match(update)
    if not match or match.phase != "joining":
        await update.message.reply_text("<b>No SOLO queue is waiting to start.</b>", parse_mode="HTML")
        return
    if not is_host(match, update.effective_user.id):
        await update.message.reply_text("<b>Only the host can use /forcestart.</b>", parse_mode="HTML")
        return
    if not match.players:
        await update.message.reply_text("<b>At least one human player must join first.</b>", parse_mode="HTML")
        return
    cancel_match_jobs(context, match.chat_id)
    add_bot_opponent(match)
    await start_match(match, context)

async def start_match(match, context):
    if match.phase != "joining":
        return
    if len(match.players) == 1:
        add_bot_opponent(match)
    if not match.players:
        await context.bot.send_message(
            match.chat_id,
            "<b>At least one player must join the SOLO queue. The queue remains open.</b>",
            parse_mode="HTML"
        )
        # Restart a fresh 50-second queue window and refresh the same lobby card.
        schedule_countdown(context, match, "joining")
        await refresh_lobby_message(context, match)
        return
    if match.queue_message_id:
        await safe_delete(context.bot, match.chat_id, match.queue_message_id)
        match.queue_message_id = None
    match.phase = "live"
    roster = list(match.players.keys())
    match.batter_id = roster[0]
    match.bowler_id = roster[1]
    match.over_batter_id = match.batter_id
    match.over_bowler_id = match.bowler_id
    match.last_bowler_id = match.bowler_id
    match.over_batter_ids = [match.batter_id]
    await send_media(
        context.bot, match.chat_id, "solo",
        "⚡ <b>THE SOLO BATTLE IS ON!</b>\n\n"
        f"👤 <b>{mention(match.host_id, match.host_name)} is ready to take on the pitch!</b>\n"
        "🔥 <b>Let the innings begin!</b>"
    )
    await context.bot.send_message(
        match.chat_id,
        f"👤 <b>SOLO LINE UP</b>\n\n" +
        "\n".join(f"<b>{i}.</b> {player_mention(p)}" for i,p in enumerate(match.players.values(),1)),
        parse_mode="HTML"
    )
    await begin_ball(match, context)

def next_in_rotation(match, after_user_id, exclude_ids=()):
    """Pick the next active player in original join order, wrapping around."""
    ordered = sorted(match.players.values(), key=lambda p: p.joined_order)
    if not ordered:
        return None
    ids = [p.user_id for p in ordered]
    try:
        start = ids.index(after_user_id)
    except ValueError:
        start = -1
    excluded = set(exclude_ids)
    for step in range(1, len(ids) + 1):
        uid = ids[(start + step) % len(ids)]
        player = match.players[uid]
        if player.active and uid not in excluded and uid != after_user_id:
            return uid
    return None


def next_eligible_batter(match, dismissed_user_id, previous_bowler_id=None):
    """Return the next not-yet-dismissed batter strictly down the Solo lineup."""
    ordered = sorted(match.players.values(), key=lambda p: p.joined_order)
    if not ordered:
        return None
    dismissed_index = next(
        (i for i, player in enumerate(ordered) if player.user_id == dismissed_user_id),
        -1,
    )
    # Never wrap to an earlier lineup slot: batting proceeds 1 -> 2 -> 3 -> ...
    for player in ordered[dismissed_index + 1:]:
        if player.active and not player.batting_done:
            return player.user_id
    return None


def remember_over_batter(match, user_id):
    if user_id and user_id not in match.over_batter_ids:
        match.over_batter_ids.append(user_id)

async def begin_ball(match, context):
    if match.phase != "live":
        return
    active_players = [p.user_id for p in match.players.values() if p.active]
    eligible_batters = [p.user_id for p in match.players.values() if p.active and not p.batting_done]
    if len(active_players) < 2 or not eligible_batters:
        await finish_match(match, context)
        return
    if (match.batter_id not in match.players or
            not match.players[match.batter_id].active or
            match.players[match.batter_id].batting_done):
        # Recovery path also follows the original lineup order, not dict order.
        ordered_eligible = sorted(
            (p for p in match.players.values() if p.active and not p.batting_done
             and p.user_id != match.bowler_id),
            key=lambda p: p.joined_order,
        )
        match.batter_id = ordered_eligible[0].user_id if ordered_eligible else None
    if match.bowler_id not in match.players or not match.players[match.bowler_id].active:
        next_bowler = next((uid for uid in active_players if uid != match.batter_id), None)
        match.bowler_id = next_bowler
    if not match.batter_id or not match.bowler_id or match.batter_id == match.bowler_id:
        await finish_match(match, context)
        return

    batter = match.players[match.batter_id]
    bowler = match.players[match.bowler_id]
    remember_over_batter(match, batter.user_id)
    match.delivery = None
    match.batter_prompt_id = None
    match.phase = "bowler"
    turn = schedule_countdown(context, match, "bowler")

    # Clear stale DM assignments and set current bowler.
    if bowler.user_id == BOT_PLAYER_ID:
        match.delivery = random.randint(1, 6)
        await context.bot.send_message(
            match.chat_id,
            "🤖 <b>Pyara Makda is preparing the delivery...</b>\n\n"
            f"🏏 <b>Upcoming delivery for {player_mention(batter)}!</b>",
            parse_mode="HTML"
        )
        await ask_batter(match, context)
        return
    PENDING_DM[bowler.user_id] = (match.chat_id, match.code, turn)

    bot_link = "https://t.me/SpideyCricketBot"
    dm_button = InlineKeyboardMarkup([[InlineKeyboardButton("📩 OPEN BOT DM", url=bot_link)]])
    # Restore the classic match-status style: run-up GIF/photo with the
    # delivery status as its caption and the OPEN BOT DM button underneath.
    status_caption = (
        "📡 <b>MATCH STATUS</b>\n\n"
        f"🏏 <b>On Strike: {player_mention(batter)} ({batter.runs} off {batter.balls_faced})</b>\n"
        f"🎯 <b>Bowling: {player_mention(bowler)} (Over: {match.overs_completed}.{len(match.over_ball_scores)})</b>\n\n"
        f"⚡ <b>{player_mention(bowler)}, your next delivery is waiting!</b>\n"
        "📩 <b>Head to your DM and make your move! 🥎</b>"
    )
    await send_media(
        context.bot, match.chat_id, "runup", status_caption,
        reply_markup=dm_button
    )
    dm_keyboard = InlineKeyboardMarkup([[
        InlineKeyboardButton(str(n), callback_data=f"bowl:{match.chat_id}:{turn}:{n}")
        for n in range(1,4)
    ],[
        InlineKeyboardButton(str(n), callback_data=f"bowl:{match.chat_id}:{turn}:{n}")
        for n in range(4,7)
    ]])
    try:
        await context.bot.send_message(
            bowler.user_id,
            f"📡 <b>LIVE MATCH UPDATE</b>\n\n"
            f"🏏 <b>Batter: {esc(batter.name)} ({batter.runs}({batter.balls_faced})*)</b>\n"
            f"🔥 <b>Recent Form: {' • '.join(map(str, batter.recent_form[-3:])) or '—'}</b>\n\n"
            f"🥎 <b>Over: {match.overs_completed}.{len(match.over_ball_scores)} balls</b>\n\n"
            "<b>Your turn: choose a delivery (1–6) below or type it here.</b>",
            reply_markup=dm_keyboard, parse_mode="HTML"
        )
    except Exception:
        await context.bot.send_message(
            match.chat_id,
            f"⚠️ <b>{player_mention(bowler)}, please open the bot DM and press Start, then use /rejoin if needed.</b>",
            parse_mode="HTML"
        )

async def bowl_callback(update, context):
    query = update.callback_query
    await query.answer()
    try:
        _, chat_id, turn, number = query.data.split(":")
        chat_id, turn, number = int(chat_id), int(turn), int(number)
    except Exception:
        return
    match = MATCHES.get(chat_id)
    if not match or match.phase != "bowler" or match.turn_id != turn:
        await query.answer("This delivery turn has expired.", show_alert=True)
        return
    if query.from_user.id != match.bowler_id:
        await query.answer("This is not your bowling turn.", show_alert=True)
        return
    await accept_delivery(match, context, query.from_user.id, number, bowler_confirmation=query.message)

async def ask_batter(match, context, bowler_confirmation=None):
    if match.phase != "bowler":
        return
    batter = match.players[match.batter_id]
    match.phase = "batter"
    turn = schedule_countdown(context, match, "batter")
    prompt = await send_media(
        context.bot, match.chat_id, "stance",
        "🚨 <b>DELIVERY INCOMING! 🥎</b>\n\n"
        f"🏏 <b>{player_mention(batter)}, you're on strike!</b>\n"
        + ("🎩 <b>HAT-TRICK BALL!</b> The bowler has taken 2 consecutive wickets.\n🔥 Can they complete the hat-trick?\n\n" if match.wicket_streak == 2 and match.hat_trick_bowler_id == match.bowler_id else "")
        + "🎯 <b>Pick your shot — send a number (1–6)!</b>"
    )
    match.batter_prompt_id = prompt.message_id if prompt else None
    if batter.user_id == BOT_PLAYER_ID:
        # Run the bot's shot on the application's event loop directly. This
        # avoids a JobQueue scheduling race that could leave the bot waiting
        # until the 50-second batter timeout and being marked AFK.
        asyncio.create_task(bot_batting_task(context, match.chat_id, turn))

    if prompt and match.bowler_id != BOT_PLAYER_ID:
        link = chat_message_link(match.chat_id, prompt.message_id)
        keyboard = InlineKeyboardMarkup([[
            InlineKeyboardButton("↩️ BACK TO GROUP", url=link)
        ]])
        confirmation = (
            f"✅ <b>Ball Delivered : {match.delivery} !</b>\n\n"
            "🏃 <b>Great delivery! Head back to the group and see what happens! 🎯🍿</b>"
        )
        try:
            if bowler_confirmation:
                await bowler_confirmation.edit_text(
                    confirmation, parse_mode="HTML", reply_markup=keyboard
                )
            else:
                await context.bot.send_message(
                    match.players[match.bowler_id].user_id,
                    confirmation, parse_mode="HTML", reply_markup=keyboard
                )
        except Exception:
            log.exception("Could not send Back to Group delivery confirmation")

async def bot_batting_task(context, chat_id, turn):
    # A short pause makes the bot's response feel like a real turn.
    await asyncio.sleep(2)
    match = MATCHES.get(chat_id)
    if (not match or match.phase != "batter" or match.turn_id != turn
            or match.batter_id != BOT_PLAYER_ID):
        return
    shot = random.choices([1, 2, 3, 4, 5, 6], weights=[12, 10, 3, 22, 3, 20])[0]
    try:
        await context.bot.send_message(
            match.chat_id, f"🤖 <b>Pyara Makda plays {shot}!</b>", parse_mode="HTML"
        )
        cancel_match_jobs(context, match.chat_id)
        await resolve_ball(match, context, shot)
    except Exception:
        log.exception("Bot batter could not complete its shot")

async def bat_callback(update, context):
    query = update.callback_query
    await query.answer()
    try:
        _, chat_id, turn, number = query.data.split(":")
        chat_id, turn, number = int(chat_id), int(turn), int(number)
    except Exception:
        return
    match = MATCHES.get(chat_id)
    if not match or match.phase != "batter" or match.turn_id != turn:
        await query.answer("This batting turn has expired.", show_alert=True)
        return
    if query.from_user.id != match.batter_id:
        await query.answer("This is not your batting turn.", show_alert=True)
        return
    cancel_match_jobs(context, match.chat_id)
    try:
        await query.edit_message_reply_markup(reply_markup=None)
    except Exception:
        pass
    await resolve_ball(match, context, number)

async def _resolve_ball_unlocked(match, context, shot, shot_message=None):
    batter = match.players[match.batter_id]
    bowler = match.players[match.bowler_id]
    delivery = match.delivery
    match.balls_done += 1
    batter.balls_faced += 1
    bowler.balls_bowled += 1
    remember_over_batter(match, batter.user_id)
    if match.over_bowler_id is None:
        match.over_bowler_id = bowler.user_id
    if shot == delivery:
        batter.outs += 1
        batter.batting_done = True
        bowler.wickets += 1
        match.over_wickets += 1
        match.over_ball_scores.append("W")
        match.over_wicket_ids.append(batter.user_id)
        duck = batter.runs == 0
        wicket_text = (
            ("🦆 <b>DUCK! OUT WITHOUT SCORING!</b> 🦆\n\n" if duck else "🔴 <b>WICKET!</b>\n\n") +
            f"🏏 <b>Batter's Shot: {shot}</b>\n\n"
            f"{random.choice(WICKET_COMMENTARY)}\n"
            f"💥 <b>{player_mention(batter)} departs for {batter.runs} runs ({batter.balls_faced} balls)!</b>"
        )
        await send_media(context.bot, match.chat_id, "duck" if duck else "wicket", wicket_text,
                         reply_to_message_id=(shot_message.message_id if shot_message else None))
        fielders = [p for p in match.players.values() if p.active and p.user_id != batter.user_id]
        fielder = random.choice(fielders) if fielders else None
        dismissal = random.choice(("run out", "caught"))
        extra_caption = wicket_fielder_caption(dismissal, fielder)
        if extra_caption:
            await context.bot.send_message(match.chat_id, extra_caption, parse_mode="HTML")
        # Restore original Solo batting order: next eligible player after the
        # dismissed batter comes in; bowling rotation is handled separately.
        match.batter_id = next_eligible_batter(match, batter.user_id, bowler.user_id)
        if match.batter_id is None:
            match.bowler_id = None
        else:
            # Prefer the existing rotation, but never end a match just because
            # no replacement bowler is available (common in 3-player Solo).
            # The current bowler remains eligible to continue this spell.
            next_bowler_id = next_in_rotation(match, bowler.user_id, {match.batter_id})
            match.bowler_id = next_bowler_id or bowler.user_id
        # If the wicket changes the bowler before the over is complete, skip
        # this over summary as requested. A wicket on the final ball still
        # allows the normal over summary.
        if len(match.over_ball_scores) < match.spell_balls:
            match.over_summary_suppressed = True
        if match.batter_id:
            remember_over_batter(match, match.batter_id)
            new_batter = match.players[match.batter_id]
            new_batter_caption = (
                "🆕 <b>NEW BATTER IN!</b>\n\n"
                f"🏏 {esc(new_batter.name)} — steps up to the crease!\n\n"
                f"⚡ 👉 {player_mention(new_batter)}, you're on strike for the next delivery. Make it count! 🔥"
            )
            await send_media(context.bot, match.chat_id, "new_batter", new_batter_caption)
    else:
        previous_runs = batter.runs
        batter.runs += shot
        bowler.runs_conceded += shot
        if shot == 4:
            batter.fours += 1
        elif shot == 6:
            batter.sixes += 1
        batter.recent_form.append(shot)
        batter.recent_form = batter.recent_form[-3:]
        match.over_runs += shot
        match.over_ball_scores.append(str(shot))
        key = f"{shot}run" if shot == 1 else f"{shot}runs"
        commentary = random.choice(RUN_COMMENTARY[shot])
        text = (
            f"🏏 <b>Batter hit: {shot}!</b>\n"
            f"💥 <b>{commentary}</b>\n\n"
            f"🏃 <b>Great shot! {player_mention(batter)}: {batter.runs} ({batter.balls_faced})!</b>"
        )
        await send_media(context.bot, match.chat_id, key, text,
                         reply_to_message_id=(shot_message.message_id if shot_message else None))
        await check_batting_milestone(match, batter, previous_runs, context)

    # Hat-trick: three consecutive wicket deliveries by the same bowler.
    if shot == delivery:
        if match.hat_trick_bowler_id == bowler.user_id:
            match.wicket_streak += 1
        else:
            match.hat_trick_bowler_id = bowler.user_id
            match.wicket_streak = 1
        if match.wicket_streak == 3:
            match.hat_tricks[bowler.user_id] = match.hat_tricks.get(bowler.user_id, 0) + 1
            await send_media(
                context.bot, match.chat_id, "hattrick",
                f"🎩 <b>HAT-TRICK!</b> 🎩\n\n🔥 {player_mention(bowler)} takes <b>3 wickets in 3 consecutive deliveries</b>!\n🏏 What a bowling performance!"
            )
    else:
        match.wicket_streak = 0
        match.hat_trick_bowler_id = None

    if match.batter_id is None or match.bowler_id is None:
        await finish_match(match, context)
        return

    # A mid-over wicket changes the bowler and suppresses that over summary.
    if len(match.over_ball_scores) >= match.spell_balls:
        mid_over_bowler_change = match.over_summary_suppressed
        if not match.over_summary_suppressed:
            await send_over_summary(match, context)
        match.overs_completed += 1
        match.over_runs = 0
        match.over_wickets = 0
        match.over_ball_scores.clear()
        match.over_batter_ids.clear()
        match.over_wicket_ids.clear()
        match.over_summary_suppressed = False
        # Rotate the bowler after a completed over for 3+ players.
        if len([p for p in match.players.values() if p.active]) > 2 and (
            mid_over_bowler_change or match.bowler_id == match.over_bowler_id
        ):
            next_bowler = next_in_rotation(match, match.bowler_id, {match.batter_id})
            if next_bowler:
                match.bowler_id = next_bowler
        match.over_batter_id = match.batter_id
        match.over_bowler_id = match.bowler_id
        remember_over_batter(match, match.batter_id)
    match.phase = "live"
    await begin_ball(match, context)


async def resolve_ball(match, context, shot, shot_message=None):
    # Atomically claim this batter turn before any Telegram await.
    lock = getattr(match, "_spidey_action_lock", None)
    if lock is None:
        lock = asyncio.Lock(); match._spidey_action_lock = lock
    async with lock:
        token = (match.code, match.turn_id, match.phase, match.delivery)
        if match.phase != "batter" or getattr(match, "_spidey_scored_token", None) == token:
            return
        match._spidey_scored_token = token
        match.phase = "resolving"
    try:
        await _resolve_ball_unlocked(match, context, shot, shot_message)
    except Exception:
        # Do not reopen an already claimed ball: duplicate taps must never score twice.
        log.exception("Error while resolving Solo/1v1 ball")
        raise

async def team_resolve_typed_shot(tm, context, shot, message):
    # Shared team scoring path for typed group shots, preserving the same 0-6 input style.
    class _FakeQuery:
        def __init__(self): self.from_user = message.from_user; self.message = message; self.data = f"teamshot:{shot}:{tm.code}"
        async def answer(self, *args, **kwargs): pass
        async def edit_message_text(self, text, **kwargs):
            await message.reply_text(text, parse_mode=kwargs.get("parse_mode"))
    class _FakeUpdate:
        def __init__(self): self.callback_query = _FakeQuery()
    await team_shot_callback(_FakeUpdate(), context)

async def text_number_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.effective_message
    user = update.effective_user
    if not msg or not user or not (msg.text or "").strip():
        return
    raw = msg.text.strip()
    if not raw.isdigit():
        return
    number = int(raw)

    # Team Mode: bowler types 1-6 in private DM; batter types 0-6 in group.
    if update.effective_chat.type == ChatType.PRIVATE:
        team_pending = PENDING_TEAM_DM.get(user.id)
        if team_pending and 1 <= number <= 6:
            chat_id, code, turn = team_pending
            tm = TEAM_MATCHES.get(chat_id)
            if tm and tm.code == code:
                await team_accept_delivery(tm, context, user.id, number, turn, source_message=msg)
            return

    if update.effective_chat.type in (ChatType.GROUP, ChatType.SUPERGROUP):
        tm = TEAM_MATCHES.get(update.effective_chat.id)
        if tm and tm.phase == "live" and user.id == tm.striker and tm.delivery is not None and 0 <= number <= 6:
            await team_resolve_typed_shot(tm, context, number, msg)
            return

    if not 1 <= number <= 6:
        return

    # Bowler can type a delivery number in the bot's private chat.
    if update.effective_chat.type == ChatType.PRIVATE:
        pending = PENDING_DM.get(user.id)
        if not pending:
            return
        chat_id, match_code, turn = pending
        match = MATCHES.get(chat_id)
        if not match or match.code != match_code or match.phase != "bowler" or match.turn_id != turn:
            PENDING_DM.pop(user.id, None)
            await msg.reply_text("<b>This bowling turn has expired.</b>", parse_mode="HTML")
            return
        if user.id != match.bowler_id:
            return
        await accept_delivery(match, context, user.id, number, source_message=msg)
        return

    # Solo batter may send 1–6 directly in the group; no reply is required.
    if update.effective_chat.type in (ChatType.GROUP, ChatType.SUPERGROUP):
        match = MATCHES.get(update.effective_chat.id)
        if not match or match.phase != "batter" or user.id != match.batter_id:
            return
        cancel_match_jobs(context, match.chat_id)
        match.batter_prompt_id = None
        await resolve_ball(match, context, number, shot_message=msg)

async def accept_delivery(match, context, user_id, number, source_message=None, bowler_confirmation=None):
    lock = getattr(match, "_spidey_action_lock", None)
    if lock is None:
        lock = asyncio.Lock(); match._spidey_action_lock = lock
    async with lock:
        token = (match.code, match.turn_id, "bowl")
        if match.phase != "bowler" or user_id != match.bowler_id or getattr(match, "_spidey_delivery_token", None) == token:
            return
        match._spidey_delivery_token = token
    cancel_match_jobs(context, match.chat_id)
    match.delivery = number
    PENDING_DM.pop(user_id, None)
    if source_message:
        await source_message.reply_text(
            f"🥎 <b>Delivery selected: {number}. Sent to the group.</b>", parse_mode="HTML"
        )
    # Keep the bowler's delivery private until the batter submits a shot.
    await ask_batter(match, context, bowler_confirmation=bowler_confirmation)

async def handle_batter_timeout(match, context):
    batter = match.players.get(match.batter_id)
    if not batter:
        await finish_match(match, context)
        return
    batter.outs += 1
    batter.batting_done = True
    batter.active = False
    batter.balls_faced += 1
    match.balls_done += 1
    match.over_wickets += 1
    match.over_ball_scores.append("W")
    match.over_wicket_ids.append(batter.user_id)
    remember_over_batter(match, batter.user_id)
    previous_bowler = match.players.get(match.bowler_id)
    if previous_bowler:
        previous_bowler.balls_bowled += 1
    duck = batter.runs == 0
    timeout_text = (
        "⏳ <b>BATTER AFK PENALTY! ⚠️</b>\n\n"
        f"🚨 {player_mention(batter)} failed to play the shot within the given time!\n\n"
        f"🏏 <b>STATUS:</b> Dismissed due to AFK timeout.\n"
        f"📊 <b>SCORE:</b> {batter.runs} ({batter.balls_faced})\n"
        f"🦆 <b>RESULT:</b> {'DUCK' if duck else 'WICKET'}\n\n"
        "🥎 The match continues!"
    )
    await context.bot.send_message(match.chat_id, timeout_text, parse_mode="HTML")
    wicket_caption = (
        ("🦆 <b>DUCK! OUT WITHOUT SCORING!</b> 🦆\n\n" if duck else "🔴 <b>WICKET!</b>\n\n") +
        f"🏏 {player_mention(batter)} is dismissed for {batter.runs} ({batter.balls_faced})."
    )
    await send_media(context.bot, match.chat_id, "duck" if duck else "wicket", wicket_caption)
    match.batter_id = next_eligible_batter(match, batter.user_id,
                                           previous_bowler.user_id if previous_bowler else None)
    next_bowler_id = next_in_rotation(
        match, previous_bowler.user_id if previous_bowler else None,
        {match.batter_id} if match.batter_id else set()
    )
    # If no alternate active bowler exists, let the previous bowler continue.
    # This prevents a 3-player Solo match from finishing after a wicket/AFK out.
    match.bowler_id = next_bowler_id or (
        previous_bowler.user_id if previous_bowler and previous_bowler.active else None
    )
    if len(match.over_ball_scores) < match.spell_balls:
        match.over_summary_suppressed = True
    if match.batter_id:
        remember_over_batter(match, match.batter_id)
        new_batter = match.players[match.batter_id]
        await send_media(context.bot, match.chat_id, "new_batter",
                         "🆕 <b>NEW BATTER IN!</b>\n\n"
                         f"🏏 {esc(new_batter.name)} — steps up to the crease!\n\n"
                         f"⚡ 👉 {player_mention(new_batter)}, you're on strike for the next delivery. Make it count! 🔥")
    if not match.batter_id or not match.bowler_id:
        await finish_match(match, context)
        return
    match.phase = "live"
    await begin_ball(match, context)


async def handle_bowler_timeout(match, context):
    bowler = match.players.get(match.bowler_id)
    batter = match.players.get(match.batter_id)
    if not bowler or not batter:
        await finish_match(match, context)
        return
    PENDING_DM.pop(bowler.user_id, None)
    # AFK bowling penalty adds six runs, but does not consume a delivery.
    previous_runs = batter.runs
    batter.runs += 6
    bowler.runs_conceded += 6
    match.over_runs += 6
    batter.recent_form.append(6)
    batter.recent_form = batter.recent_form[-3:]
    await check_batting_milestone(match, batter, previous_runs, context)
    await send_media(
        context.bot, match.chat_id, "6runs",
        "⏳ <b>BOWLER AFK PENALTY! ⚠️</b>\n\n"
        f"🚨 {player_mention(bowler)} failed to deliver the ball within the given time!\n\n"
        "➕ <b>PENALTY: +6 RUNS | Removed from the Solo lineup.</b>\n\n"
        "🔒 You can rejoin using /rejoin if the host approves the queue.\n\n"
        f"👉 <b>Next Bowler:</b> {player_mention(next_in_rotation(match, bowler.user_id, {match.batter_id}) and match.players[next_in_rotation(match, bowler.user_id, {match.batter_id})]) if next_in_rotation(match, bowler.user_id, {match.batter_id}) else 'Waiting for an eligible bowler'}\n\n"
        "📩 Check your DM for the next delivery!\n"
        "🏏 The match continues..."
    )
    bowler.active = False
    next_bowler_id = next_in_rotation(match, bowler.user_id, {match.batter_id})
    match.bowler_id = next_bowler_id
    if not match.bowler_id:
        await context.bot.send_message(match.chat_id,
            "⏸️ <b>No eligible bowler is available. Host approval is needed for a player to /rejoin.</b>",
            parse_mode="HTML")
        match.phase = "live"
        return
    match.phase = "live"
    await begin_ball(match, context)

async def create_join_request(update, context, match, rejoin=False):
    user = update.effective_user
    # Avoid duplicate pending requests.
    key = f"joinreq:{match.chat_id}:{user.id}"
    if context.application.bot_data.get(key):
        await update.message.reply_text("<b>Your request is already waiting for the host.</b>", parse_mode="HTML")
        return
    context.application.bot_data[key] = True
    label = "wants to rejoin the match" if rejoin else "wants to join the ongoing match"
    caption = (
        "📩 <b>SOLO MATCH JOIN REQUEST</b>\n\n"
        f"👤 <b>{mention(user.id, user.full_name)} {label}!</b>\n"
        f"🎮 <b>{mention(match.host_id, match.host_name)}, a new player is waiting for your approval.</b>"
    )
    keyboard = InlineKeyboardMarkup([[
        InlineKeyboardButton("✅ ACCEPT", callback_data=f"joinaccept:{match.chat_id}:{user.id}:{int(rejoin)}"),
        InlineKeyboardButton("❌ DENY", callback_data=f"joindeny:{match.chat_id}:{user.id}")
    ]])
    await context.bot.send_message(
        match.chat_id, caption, reply_markup=keyboard, parse_mode="HTML"
    )

async def rejoin(update, context):
    match = get_match(update)
    if not match or match.phase not in {"live", "bowler", "batter"}:
        await update.message.reply_text("<b>There is no live SOLO match to rejoin.</b>", parse_mode="HTML")
        return
    player = match.players.get(update.effective_user.id)
    if not player or player.active:
        await update.message.reply_text("<b>You do not have a pending rejoin request.</b>", parse_mode="HTML")
        return
    await create_join_request(update, context, match, rejoin=True)

async def join_request_callback(update, context):
    query = update.callback_query
    await query.answer()
    try:
        action, chat_id, user_id, *rest = query.data.split(":")
        chat_id, user_id = int(chat_id), int(user_id)
    except Exception:
        return
    match = MATCHES.get(chat_id)
    if not match or not is_host(match, query.from_user.id):
        await query.answer("Only the host can decide this request.", show_alert=True)
        return
    key = f"joinreq:{chat_id}:{user_id}"
    context.application.bot_data.pop(key, None)
    if action == "joindeny":
        await query.edit_message_text("❌ <b>Joining request rejected.</b>", parse_mode="HTML")
        return
    rejoining = bool(int(rest[0])) if rest else False
    player = match.players.get(user_id)
    if player and rejoining:
        player.active = True
        # A dismissed/AFK batter keeps batting_done=True; rejoin restores only
        # any still-pending bowling eligibility, never a second batting turn.
    elif player is None:
        try:
            chat_member = await context.bot.get_chat_member(chat_id, user_id)
            user = chat_member.user
            match.players[user_id] = Player(
                user_id=user_id, name=user.full_name, username=user.username,
                joined_order=max([p.joined_order for p in match.players.values()] + [0]) + 1
            )
        except Exception:
            await query.message.reply_text("<b>Could not add this player. Ask them to send /joinsolo in the group.</b>", parse_mode="HTML")
            return
    else:
        await query.message.reply_text("<b>This player is already active.</b>", parse_mode="HTML")
        return
    added = match.players.get(user_id)
    await query.edit_message_text(f"✅ <b>{player_mention(added)} added to the SOLO queue!</b>\n👥 Total Players: {len(match.players)}", parse_mode="HTML")
    if match.phase in {"live", "bowler", "batter"} and (match.batter_id is None or match.bowler_id is None):
        await begin_ball(match, context)

async def scoreboard(update, context):
    match = get_match(update)
    if not match:
        await update.message.reply_text("<b>No match found.</b>", parse_mode="HTML")
        return
    players = sorted(
        match.players.values(),
        key=lambda p: (p.runs, p.wickets, -p.outs),
        reverse=True
    )
    lines = []
    for i, p in enumerate(players, 1):
        status = ("🏏 Innings completed" if p.batting_done else "🟢 Eligible") if p.active else "❌ Removed"
        lines.append(
            f"<b>{i}.</b> {player_mention(p)} — <b>{p.runs} runs | {p.wickets} wickets</b> — {status}"
        )
    await update.message.reply_text(
        "📊 <b>SOLO SCOREBOARD</b>\n\n" + ("\n".join(lines) if lines else "<i>No players.</i>") +
        f"\n\n🏏 <b>Total Balls Played: {match.balls_done}</b>",
        parse_mode="HTML"
    )

async def send_over_summary(match, context):
    bowler = match.players.get(match.over_bowler_id) if match.over_bowler_id else None
    if not bowler:
        bowler = match.players.get(match.bowler_id)
    balls = match.over_ball_scores or []
    ball_text = " • ".join(str(x) for x in balls) if balls else "—"
    batter_ids = match.over_batter_ids or ([match.over_batter_id] if match.over_batter_id else [])
    header_mentions = " & ".join(player_mention(match.players[uid]) for uid in batter_ids if uid in match.players)
    lines = []
    wicket_ids = set(match.over_wicket_ids)
    for uid in batter_ids:
        player = match.players.get(uid)
        if not player:
            continue
        sr = (player.runs / player.balls_faced * 100) if player.balls_faced else 0.0
        line = f"🏏 {player_mention(player)}: {player.runs} ({player.balls_faced}) • SR {sr:.1f}"
        if uid in wicket_ids:
            lines.append("🔴 <b>WICKET</b>\n└ " + line)
        elif uid == match.batter_id:
            lines.append("👉🏻 <b>ON BATTING</b>\n└ " + line)
        else:
            lines.append("🏏 <b>BATTER</b>\n└ " + line)
    if not lines:
        lines.append("👉🏻 <b>ON BATTING</b>\n└ No batter data")
    await context.bot.send_message(
        match.chat_id,
        "🏁 <b>OVER COMPLETED!</b>\n\n"
        f"🎾 {player_mention(bowler) if bowler else '—'} vs {header_mentions or '—'}\n\n"
        "📊 <b>OVER SCORECARD</b>\n"
        f"├ Bowler: {esc(bowler.name) if bowler else '—'}\n"
        f"├ Runs: {match.over_runs} R\n"
        f"├ Wickets: {match.over_wickets} W\n"
        f"└ Ball-by-Ball: [ {ball_text} ]\n\n"
        + "\n\n".join(lines),
        parse_mode="HTML"
    )

def make_solo_scorecard(match):
    """Create the existing final scorecard layout in Spidey's red/white/black theme."""
    W, H = 1600, 1000
    bg = (12, 12, 16)
    blue = (190, 0, 35)       # Kept variable name to preserve the original layout code.
    accent = (235, 25, 55)
    white = (255, 255, 255)
    pale = (238, 238, 242)
    img = Image.new("RGB", (W, H), bg)
    d = ImageDraw.Draw(img)
    f_brand = _load_scorecard_font(34, "heading")
    f_title = _load_scorecard_font(78, "heading")
    f_head = _load_scorecard_font(32, "heading")
    f_name = _load_scorecard_font(25, "name")
    f_small = _load_scorecard_font(21, "regular")
    f_score = _load_scorecard_font(27, "stats")
    # Asymmetric panels; distinct from the supplied reference layout.
    d.rounded_rectangle((55, 55, 1545, 945), radius=42, fill=(24, 24, 29), outline=(205, 0, 35), width=3)
    d.rounded_rectangle((85, 85, 1515, 275), radius=30, fill=blue)
    d.text((125, 112), "♛  SPIDEY CRICKET BOT", font=f_brand, fill=white)
    d.text((125, 166), "MATCH SCORE", font=f_title, fill=white)
    players = sorted(match.players.values(), key=lambda p: (p.runs, p.wickets, -p.outs), reverse=True)
    winner = players[0] if players else None
    if winner:
        d.rounded_rectangle((1040, 115, 1460, 245), radius=24, fill=(255, 255, 255))
        d.text((1070, 132), "TOP PERFORMER", font=f_small, fill=blue)
        _draw_scorecard_text(d, (1070, 172), winner.name[:22], f_name, bg)
    d.text((120, 320), "FINAL STANDINGS", font=f_head, fill=white)
    d.text((1160, 325), "RUNS (BALLS)   WKTS", font=f_small, fill=pale)
    y = 385
    max_runs = max([p.runs for p in players] + [1])
    for i, player in enumerate(players[:10], 1):
        d.rounded_rectangle((105, y-12, 1495, y+76), radius=18, fill=(255, 255, 255) if i == 1 else (38, 38, 44))
        fg = bg if i == 1 else white
        badge = (205, 0, 35)
        d.rounded_rectangle((125, y+5, 178, y+58), radius=14, fill=badge)
        d.text((142, y+13), str(i), font=f_name, fill=bg)
        _draw_scorecard_text(d, (205, y+8), player.name[:27], f_name, fg)
        bar_x, bar_y, bar_w = 650, y+25, 340
        d.rounded_rectangle((bar_x, bar_y, bar_x+bar_w, bar_y+18), radius=9, fill=(220, 220, 225) if i == 1 else (75, 75, 82))
        fill_w = max(8, int(bar_w * player.runs / max_runs))
        d.rounded_rectangle((bar_x, bar_y, bar_x+fill_w, bar_y+18), radius=9, fill=accent)
        d.text((1040, y+10), f"{player.runs} ({player.balls_faced})", font=f_score, fill=fg)
        d.text((1320, y+13), str(player.wickets), font=f_score, fill=fg)
        y += 92
        if y > 850:
            break
    d.line((120, 875, 1480, 875), fill=(205, 0, 35), width=2)
    d.text((125, 895), "SOLO MATCH  •  FINAL SCORECARD", font=f_small, fill=pale)
    d.text((1190, 895), f"BALLS PLAYED: {match.balls_done}", font=f_small, fill=pale)
    out = io.BytesIO()
    img.save(out, format="PNG", optimize=True)
    out.seek(0)
    out.name = "spidey_solo_scorecard.png"
    return out

async def finish_match(match, context):
    if match.phase == "finished":
        return
    cancel_match_jobs(context, match.chat_id)
    match.phase = "finished"
    match.turn_id += 1
    if match.over_ball_scores:
        if not match.over_summary_suppressed:
            await send_over_summary(match, context)
        match.over_ball_scores.clear()
    for uid, pending in list(PENDING_DM.items()):
        if pending[0] == match.chat_id:
            PENDING_DM.pop(uid, None)
    try:
        scorecard = make_solo_scorecard(match)
        await context.bot.send_photo(
            match.chat_id, photo=scorecard,
            caption=final_scoreboard_caption(match), parse_mode="HTML"
        )
    except Exception:
        log.exception("Could not generate/send Solo scorecard image")
    if match.pom_sent:
        return
    match.pom_sent = True
    players = list(match.players.values())
    if not players:
        return
    pom = max(players, key=lambda p: (p.runs + p.wickets * 20, p.runs, p.wickets))
    try:
        _solo_stats_payload(match)
    except Exception:
        log.exception("Solo career stats could not be recorded")
    # Prefer the winner's Telegram PFP; use the owner-configured default image if unavailable.
    caption = (
        "🏆 PLAYER OF THE MATCH 🏆\n\n"
        f"🌟 — {player_mention(pom)} stole the show!\n"
        f"🏏 RUNS: {pom.runs}\n"
        f"🥎 WICKETS: {pom.wickets}\n\n"
        "🔥 An outstanding performance that made the difference!"
    )
    profile_bytes = None
    try:
        if pom.user_id != BOT_PLAYER_ID:
            photos = await context.bot.get_user_profile_photos(pom.user_id, limit=1)
            if photos and photos.total_count:
                photo_file = await context.bot.get_file(photos.photos[0][-1].file_id)
                profile_bytes = bytes(await photo_file.download_as_bytearray())
    except Exception:
        log.exception("Could not fetch Solo POTM profile photo; trying default image")
    if profile_bytes:
        try:
            await context.bot.send_photo(match.chat_id, photo=io.BytesIO(profile_bytes), caption=caption, parse_mode="HTML")
            return
        except Exception:
            log.exception("Could not send Solo POTM profile image; trying default image")
    fallback = MEDIA.get("potm_default")
    if isinstance(fallback, list): fallback = fallback[-1] if fallback else None
    if isinstance(fallback, dict): fallback = fallback.get("file_id")
    if fallback:
        try:
            await context.bot.send_photo(match.chat_id, photo=fallback, caption=caption, parse_mode="HTML")
            return
        except Exception:
            log.exception("Could not send default Solo POTM image")
    await context.bot.send_message(match.chat_id, caption, parse_mode="HTML")

def final_scoreboard_caption(match):
    players = sorted(match.players.values(), key=lambda p: (p.runs, p.wickets), reverse=True)
    lines = []
    for i, p in enumerate(players, 1):
        sr = (p.runs / p.balls_faced * 100) if p.balls_faced else 0.0
        lines.append(
            f"<b>{i}. {player_mention(p)}</b>\n"
            f"   🏏 <b>{p.runs} ({p.balls_faced})</b> | SR: <b>{sr:.1f}</b>\n"
            f"   4️⃣ Fours: <b>{p.fours}</b> | 6️⃣ Sixes: <b>{p.sixes}</b>\n"
            f"   🎯 Wickets: <b>{p.wickets}</b>"
        )
    return "📊 <b>FINAL SCOREBOARD</b>\n\n" + ("\n\n".join(lines) if lines else "No players.")

async def batting(update, context):
    tm = TEAM_MATCHES.get(update.effective_chat.id)
    if not tm or tm.phase == "finished":
        await update.message.reply_text("⚠️ /batting is available only in an active Team Mode match.")
        return
    await team_select_batting(update, context)

async def bowling(update, context):
    tm = TEAM_MATCHES.get(update.effective_chat.id)
    if not tm or tm.phase == "finished":
        await update.message.reply_text("⚠️ /bowling is available only in an active Team Mode match.")
        return
    await team_select_bowling(update, context)

async def select_role(update, context, role):
    match = get_match(update)
    if not match or not is_host(match, update.effective_user.id):
        await update.message.reply_text("<b>Only the host can select players.</b>", parse_mode="HTML")
        return
    if not context.args:
        await update.message.reply_text(
            f"<b>Usage: /{role} PLAYER_NUMBER</b>\nUse /teams to see lineup numbers.",
            parse_mode="HTML"
        )
        return
    try:
        number = int(context.args[0])
        player = list(match.players.values())[number-1]
    except (ValueError, IndexError):
        await update.message.reply_text("<b>Invalid player number. Check /teams.</b>", parse_mode="HTML")
        return
    if not player.active:
        await update.message.reply_text("<b>That player is not currently active.</b>", parse_mode="HTML")
        return
    if role == "batter":
        match.batter_id = player.user_id
    else:
        match.bowler_id = player.user_id
    await update.message.reply_text(
        f"✅ <b>{player_mention(player)} selected as {role}.</b>", parse_mode="HTML"
    )

# ---------------- TEAM MATCH ENGINE ----------------
def team_match_batter(tm, uid):
    return tm.match_batter_stats.setdefault(uid, {"runs": 0, "balls": 0, "fours": 0, "sixes": 0, "outs": 0})

def team_match_bowler(tm, uid):
    return tm.match_bowler_stats.setdefault(uid, {"runs": 0, "wickets": 0, "balls": 0, "overs": {}})

def team_record_bowler_ball(tm, uid, runs=0, wicket=False, legal=True, over_number=None):
    if uid is None:
        return
    agg = team_match_bowler(tm, uid)
    if over_number is None:
        over_number = tm.legal_balls // 6 + (1 if tm.legal_balls % 6 else 0)
    if over_number <= 0:
        over_number = 1
    key = f"{tm.innings}-{over_number}"
    over = agg["overs"].setdefault(key, {"innings": tm.innings, "over": over_number, "runs": 0, "wickets": 0, "balls": 0})
    agg["runs"] += runs
    over["runs"] += runs
    if legal:
        agg["balls"] += 1
        over["balls"] += 1
    if wicket:
        agg["wickets"] += 1
        over["wickets"] += 1

def wicket_fielder_caption(dismissal, fielder):
    if not fielder:
        return None
    # Solo fielders are Player dataclass instances; Team fielders are
    # Telegram User objects. Support both without changing either mode.
    if hasattr(fielder, "user_id"):
        who = mention(fielder.user_id, fielder.name)
    else:
        who = mention(fielder.id, fielder.full_name)
    if dismissal == "run out":
        return f"🏃 <b>RUN OUT!</b> {who} fires it flat over the stumps and the keeper does the rest."
    return f"🧤 <b>CAUGHT!</b> Skied to mid-on and {who} settled under it. Simple, but they all count."

def team_member(tm, uid):
    for side in ("a", "b"):
        if uid in tm.teams[side]: return side, tm.teams[side][uid]
    return None, None

def team_player_line(i, user):
    return f"{i}. {mention(user.id, user.full_name)}"

async def team_join(update, context, side):
    chat=update.effective_chat; user=update.effective_user
    if chat.type not in (ChatType.GROUP, ChatType.SUPERGROUP): return
    tm=TEAM_MATCHES.get(chat.id)
    if not tm or tm.phase != "joining":
        await context.bot.send_message(update.effective_chat.id, "There is no open Team Match registration."); return
    other="b" if side=="a" else "a"
    if user.id in tm.teams[other]:
        await context.bot.send_message(update.effective_chat.id, "You have already joined the other team."); return
    if user.id in tm.teams[side]:
        await context.bot.send_message(update.effective_chat.id, "You are already in this team."); return
    tm.teams[side][user.id]=user
    # Refresh the single registration card in-place; do not spam the group.
    if getattr(tm, "registration_message_id", None):
        try:
            await context.bot.edit_message_text(team_registration_text(tm), tm.chat_id, tm.registration_message_id, parse_mode="HTML")
        except Exception:
            pass
    await context.bot.send_message(
        tm.chat_id,
        f"⚡️ {mention(user.id, user.full_name)} joined Team {side.upper()}!",
        parse_mode="HTML"
    )

async def joina(update, context): await team_join(update, context, "a")
async def joinb(update, context): await team_join(update, context, "b")

async def team_captain_callback(update, context):
    q=update.callback_query
    try: _,side,code=q.data.split(":")
    except ValueError:return
    tm=TEAM_MATCHES.get(q.message.chat_id)
    if not tm or tm.code!=code or tm.phase!="captains":
        await q.answer("Captain selection expired.",show_alert=True); return
    actual,_=team_member(tm,q.from_user.id)
    if actual!=side:
        await q.answer("You can only captain your own team.",show_alert=True); return
    if side in tm.captains:
        await q.answer("This team already selected its captain.",show_alert=True); return
    tm.captains[side]=q.from_user.id
    await q.answer(f"{q.from_user.full_name} selected as Team {side.upper()} captain.")
    if len(tm.captains)==2:
        tm.phase="toss_call"
        try: await q.message.delete()
        except Exception: pass
        tm.captain_announcement_ids = {}
        for side, label in (("a", "🅰️ Team A"), ("b", "🅱️ Team B")):
            cap_id = tm.captains[side]
            announcement=await context.bot.send_message(tm.chat_id, f"👑 <b>{label} Captain:</b> — {mention(cap_id, tm.teams[side][cap_id].full_name)}", parse_mode="HTML")
            tm.captain_announcement_ids[side]=announcement.message_id
        kb = InlineKeyboardMarkup([[InlineKeyboardButton("🪙 HEADS", callback_data=f"teamcall:heads:{tm.code}"), InlineKeyboardButton("🪙 TAILS", callback_data=f"teamcall:tails:{tm.code}")]])
        msg = await send_media(context.bot, tm.chat_id, "toss", f"🪙 <b>THE TOSS IS ON!</b> 🏏\n\n🅱️ {mention(tm.captains['b'], tm.teams['b'][tm.captains['b']].full_name)}, it's your call!\n\n🎯 What will you choose for the toss?\nMake your call and let destiny decide! 🔥", reply_markup=kb)
        tm.toss_message_id = msg.message_id

async def team_call_callback(update, context):
    q = update.callback_query
    try: _, call, code = q.data.split(":")
    except ValueError: return
    tm = TEAM_MATCHES.get(q.message.chat_id)
    if not tm or tm.code != code or tm.phase != "toss_call":
        await q.answer("Toss call has expired.", show_alert=True); return
    if q.from_user.id != tm.captains.get("b"):
        await q.answer("Only Team B captain can call the toss.", show_alert=True); return
    tm.toss_call = call
    coin = random.choice(["heads", "tails"])
    tm.toss_winner = "b" if coin == call else "a"
    tm.phase = "toss"
    winner = tm.toss_winner
    cap = tm.captains[winner]
    cap_name = tm.teams[winner][cap].full_name
    kb = InlineKeyboardMarkup([[InlineKeyboardButton("🏏 BAT", callback_data=f"teamchoice:bat:{tm.code}"), InlineKeyboardButton("🥎 BOWL", callback_data=f"teamchoice:bowl:{tm.code}")]])
    caption = f"🪙 <b>Coin lands: {coin.upper()}!</b>\n\n🏆 <b>Team {winner.upper()} wins the toss!</b>\n\n👉 {mention(cap, cap_name)}, choose to bat or bowl!"
    await q.answer()
    try:
        if MEDIA.get("toss"):
            await q.edit_message_caption(caption=caption, parse_mode="HTML", reply_markup=kb)
        else:
            await q.edit_message_text(caption, parse_mode="HTML", reply_markup=kb)
    except Exception:
        await context.bot.send_message(tm.chat_id, caption, parse_mode="HTML", reply_markup=kb)

async def team_choice_callback(update,context):
    q=update.callback_query
    try:_,choice,code=q.data.split(":")
    except ValueError:return
    tm=TEAM_MATCHES.get(q.message.chat_id)
    if not tm or tm.code!=code or tm.phase!="toss":
        await q.answer("Toss decision expired.", show_alert=True); return
    winner=getattr(tm,"toss_winner",None)
    if q.from_user.id!=tm.captains.get(winner):
        await q.answer("Only the toss-winning captain can choose.",show_alert=True);return
    tm.batting_team=winner if choice=="bat" else ("b" if winner=="a" else "a")
    tm.bowling_team="b" if tm.batting_team=="a" else "a"
    tm.phase="lineup"
    # Team labels are display names based on captains; team identity remains a/b internally.
    tm.team_names = {side: f"TEAM {tm.teams[side][tm.captains[side]].full_name.upper()}" for side in ("a", "b")}
    tm.first_innings_side = tm.batting_team
    decision = f"✅ <b>DECISION LOCKED!</b>\n\n🏏 {tm.team_names[winner]} will {choice.upper()} first!\n\n🔥 Let the battle begin!"
    await q.answer()
    try:
        if q.message.photo or q.message.video or q.message.animation:
            await q.edit_message_caption(caption=decision, parse_mode="HTML", reply_markup=None)
        else:
            await q.edit_message_text(decision, parse_mode="HTML", reply_markup=None)
    except Exception: pass
    await send_media(context.bot, tm.chat_id, "batting_squad", team_lineup_text(tm))
    if len(tm.teams[tm.batting_team]) == 1 and len(tm.teams[tm.bowling_team]) == 1:
        batter = next(iter(tm.teams[tm.batting_team].values()))
        bowler = next(iter(tm.teams[tm.bowling_team].values()))
        tm.striker = batter.id
        tm.non_striker = batter.id  # One-player batting side: one unique batter, both ends represented internally.
        tm.bowler = bowler.id
        tm.selected_openers = [batter.id]
        tm.batting_lineup_locked = True
        tm.batter_stats.setdefault(batter.id, {"runs":0,"balls":0,"out":False,"recent":[],"fours":0,"sixes":0})
        tm.bowler_stats.setdefault(bowler.id, {"runs":0,"wickets":0,"balls":0,"dots":0})
        await send_media(context.bot, tm.chat_id, team_media_key(tm, "Striker"), f"⚡ <b>ON STRIKE!</b>\n🏏 — {mention(batter.id, batter.full_name)} takes the striker's end!")
        await team_maybe_start_live(tm, context, tm.chat_id)


def team_lineup_text(tm, side=None):
    side = side or tm.batting_team
    title = "🏏 BATTING LINEUP" if side == tm.batting_team else "🥎 BOWLING LINEUP"
    team_label = getattr(tm, "team_names", {}).get(side, f"TEAM {side.upper()}")
    roster = "\n".join(team_player_line(i,u) for i,u in enumerate(tm.teams[side].values(),1)) or "No players yet!"
    if side == tm.batting_team:
        cap=tm.captains.get(side)
        cap_user=tm.teams[side].get(cap) if cap else None
        instruction = f"🎯 Batting Captain: — {mention(cap,cap_user.full_name)}\nSelect openers with /batting NUMBER" if cap_user else "🎯 Select openers with /batting NUMBER"
    else:
        cap=tm.captains.get(side)
        cap_user=tm.teams[side].get(cap) if cap else None
        instruction = f"🎯 Bowling Captain: — {mention(cap,cap_user.full_name)}\nSelect bowler with /bowling NUMBER" if cap_user else "🎯 Select bowler with /bowling NUMBER"
    side_icon = "🅰️" if side == "a" else "🅱️"
    return f"{title}\n\n{side_icon} <b>{team_label}</b>\n{roster}\n\n{instruction}"

async def team_select_batting(update,context):
    tm=TEAM_MATCHES.get(update.effective_chat.id)
    if not tm or tm.phase not in ("lineup","live"):
        await context.bot.send_message(update.effective_chat.id, "Team batting lineup is not open.");return
    side,_=team_member(tm,update.effective_user.id)
    if update.effective_user.id not in (tm.captains.get(tm.batting_team),OWNER_ID):
        await context.bot.send_message(update.effective_chat.id, "Only the batting captain can select openers.");return
    if tm.delivery is not None:
        await context.bot.send_message(update.effective_chat.id, "Wait until the current delivery is completed."); return
    if not context.args:
        await send_media(context.bot, update.effective_chat.id, "batting_squad", team_lineup_text(tm, tm.batting_team));return
    try: n=int(context.args[0]); player=list(tm.teams[tm.batting_team].values())[n-1]
    except (ValueError,IndexError):
        await context.bot.send_message(update.effective_chat.id, "Invalid lineup number.");return
    uid=player.id
    auto_non_striker = None
    if tm.striker is None:
        if uid in (tm.striker, tm.non_striker) or tm.batter_stats.get(uid, {}).get("out"):
            await context.bot.send_message(update.effective_chat.id, "Choose an eligible batter."); return
        is_opening_striker = len(tm.selected_openers) == 0
        tm.striker = uid
        tm.batter_stats.setdefault(uid, {"runs":0,"balls":0,"out":False,"recent":[],"fours":0,"sixes":0})
        if len(tm.selected_openers) < 2:
            tm.selected_openers.append(uid)
        if tm.non_striker is None and len(tm.teams[tm.batting_team]) == 1:
            tm.non_striker = uid
        elif tm.non_striker is None and len(tm.teams[tm.batting_team]) == 2 and tm.wickets[tm.batting_team] == 0 and len(tm.selected_openers) == 1:
            other = next(x for x in tm.teams[tm.batting_team] if x != uid)
            tm.non_striker = other
            auto_non_striker = other
            tm.selected_openers.append(other)
            tm.batter_stats.setdefault(other, {"runs":0,"balls":0,"out":False,"recent":[],"fours":0,"sixes":0})
            # Announcements are sent below in striker-first order.
        if is_opening_striker:
            await send_media(context.bot, tm.chat_id, team_media_key(tm, "Striker"), f"⚡ <b>ON STRIKE!</b>\n🏏 — {mention(uid, player.full_name)} takes the striker's end!")
        else:
            await send_media(context.bot, tm.chat_id, team_media_key(tm, "new_batter"), f"🆕 <b>NEW BATTER IN!</b>\n🏏 — {mention(uid, player.full_name)} takes the crease!")
        if auto_non_striker is not None:
            other = auto_non_striker
            await send_media(context.bot, tm.chat_id, team_media_key(tm, "NonStriker"), f"🎯 <b>AT THE OTHER END!</b>\n🏏 — {mention(other, tm.teams[tm.batting_team][other].full_name)} takes the non-striker's end!")
    elif tm.non_striker is None:
        if uid == tm.striker or tm.batter_stats.get(uid, {}).get("out"):
            await context.bot.send_message(update.effective_chat.id, "Choose a different non-striker."); return
        tm.non_striker = uid
        if tm.awaiting_new_batter_at_non_striker:
            tm.batter_stats.setdefault(uid, {"runs":0,"balls":0,"out":False,"recent":[],"fours":0,"sixes":0})
            await send_media(context.bot, tm.chat_id, team_media_key(tm, "new_batter"), f"🆕 <b>NEW BATTER IN!</b>\n🏏 — {mention(uid, player.full_name)} takes the non-striker's end!")
            tm.awaiting_new_batter_at_non_striker = False
        else:
            if len(tm.selected_openers) < 2: tm.selected_openers.append(uid)
            tm.batter_stats.setdefault(uid, {"runs":0,"balls":0,"out":False,"recent":[],"fours":0,"sixes":0})
            await send_media(context.bot, tm.chat_id, team_media_key(tm, "NonStriker"), f"🎯 <b>AT THE OTHER END!</b>\n🏏 — {mention(uid, player.full_name)} takes the non-striker's end!")
    else:
        if uid in (tm.striker, tm.non_striker) or tm.batter_stats.get(uid, {}).get("out"):
            await context.bot.send_message(update.effective_chat.id, "Choose an eligible new batter."); return
        tm.striker = uid
        tm.batter_stats.setdefault(uid, {"runs":0,"balls":0,"out":False,"recent":[],"fours":0,"sixes":0})
        await send_media(context.bot, tm.chat_id, team_media_key(tm, "new_batter"), f"🆕 <b>NEW BATTER IN!</b>\n🏏 — {mention(uid, player.full_name)} takes the crease!")
    await team_maybe_start_live(tm,context,update.effective_chat.id)

async def team_select_bowling(update,context):
    tm=TEAM_MATCHES.get(update.effective_chat.id)
    if not tm or tm.phase not in ("lineup","live"):
        await context.bot.send_message(update.effective_chat.id, "Team bowling lineup is not open.");return
    if update.effective_user.id not in (tm.captains.get(tm.bowling_team),OWNER_ID):
        await context.bot.send_message(update.effective_chat.id, "Only the bowling captain can select the bowler.");return
    if tm.bowler is not None:
        await context.bot.send_message(update.effective_chat.id, "The current bowler's spell is still active."); return
    if not getattr(tm, "batting_lineup_locked", False):
        await context.bot.send_message(update.effective_chat.id, "The batting captain must select the batting lineup first."); return
    if not context.args:
        await send_media(context.bot, update.effective_chat.id, "bowling_squad", team_lineup_text(tm, tm.bowling_team));return
    try:n=int(context.args[0]);player=list(tm.teams[tm.bowling_team].values())[n-1]
    except (ValueError,IndexError):
        await context.bot.send_message(update.effective_chat.id, "Invalid lineup number.");return
    if len(tm.teams[tm.bowling_team]) > 1 and getattr(tm, "last_over_bowler", None) == player.id:
        await context.bot.send_message(update.effective_chat.id, "The same bowler cannot bowl consecutive overs."); return
    tm.bowler=player.id
    await team_maybe_start_live(tm,context,update.effective_chat.id)

async def team_maybe_start_live(tm,context,chat_id):
    if tm.striker and tm.non_striker:
        tm.batting_lineup_locked=True
    if not tm.striker or not tm.non_striker or not tm.bowler:return
    tm.phase="live";tm.match_started=True
    for uid in (tm.striker,tm.non_striker): tm.batter_stats.setdefault(uid,{"runs":0,"balls":0,"out":False,"fours":0,"sixes":0})
    tm.bowler_stats.setdefault(tm.bowler,{"runs":0,"wickets":0,"balls":0,"dots":0})
    await team_publish_score(tm,context,first=True)
    await team_next_delivery(tm,context)

async def team_score_caption(tm):
    bat=tm.batting_team; bowl=tm.bowling_team
    def batter(uid):
        p=tm.teams[bat][uid];st=tm.batter_stats.setdefault(uid,{"runs":0,"balls":0,"out":False,"fours":0,"sixes":0})
        sr=st['runs']*100/st['balls'] if st['balls'] else 0
        extra = ""
        if tm.match_mode == "test":
            test_batter_state(st)
            max_hearts = 4 if st.get("heart_100") else 3
            loft_text = "🚀 Loft Ready" if st.get("loft_unlocked") else f"🔒 Loft {st.get('loft_progress', 0)}/10"
            extra = f" · ❤️ {st['hearts']}/{max_hearts} · {loft_text}"
        return f"{mention(uid,p.full_name)} — <b>{st['runs']} ({st['balls']}b)</b> · SR: {sr:.1f}{extra}"
    bs=tm.bowler_stats.setdefault(tm.bowler,{"runs":0,"wickets":0,"balls":0,"dots":0}) if tm.bowler else {"runs":0,"wickets":0,"balls":0,"dots":0}
    ov=f"{tm.legal_balls//6}.{tm.legal_balls%6}"
    bat_name = getattr(tm, "team_names", {}).get(bat, f"TEAM {bat.upper()}")
    suffix = {1:"st", 2:"nd", 3:"rd", 4:"th"}.get(tm.innings, "th")
    lines=[f"🏏 <b>{bat_name} · {tm.innings}{suffix} Innings</b>","","🏏 <b>BATTING</b>"]
    if tm.striker:
        lines.append("⭐ "+batter(tm.striker))
    if tm.non_striker and tm.non_striker != tm.striker:
        lines.append(batter(tm.non_striker))
    partnership_ids = {uid for uid in (tm.striker, tm.non_striker) if uid is not None}
    partnership_runs = sum(tm.batter_stats.get(uid, {}).get("runs", 0) for uid in partnership_ids)
    lines += ["",f"Partnership: <b>{partnership_runs} runs</b>","","🥎 <b>BOWLING</b>"]
    bowler=tm.teams[bowl].get(tm.bowler)
    if bowler: lines.append(f"{mention(tm.bowler,bowler.full_name)} — <b>{bs['runs']}/{bs['wickets']} · {bs['balls']//6}.{bs['balls']%6} Ov</b>\nEco {bs['runs']/(bs['balls']/6):.2f} · Dot balls {bs.get('dots',0)}" if bs['balls'] else f"{mention(tm.bowler,bowler.full_name)} — <b>0/0 · 0.0 Ov</b>\nEco 0.00 · Dot balls 0")
    lines += ["",f"📊 <b>SCORE: {tm.total[bat]}/{tm.wickets[bat]} ({ov}/{tm.overs})</b>"]
    if tm.innings==2 or (tm.match_mode == "test" and tm.innings==4):
        need=max(0,tm.target-tm.total[bat]);remaining=max(0,tm.overs*6-tm.legal_balls)
        crr=tm.total[bat]*6/tm.legal_balls if tm.legal_balls else 0
        rrr=need*6/remaining if remaining else 0
        lines += ["","🎯 <b>CHASE</b>",f"Target: {tm.target} · Need: {need} runs",f"CRR: {crr:.2f} · RRR: {rrr:.2f}"]
    return "\n".join(lines)

def make_team_score_image(tm):
    im=Image.new("RGB",(1000,520),(20,29,48));d=ImageDraw.Draw(im)
    f1=_font(42);f2=_font(28);f3=_font(24)
    d.text((40,25),f"{getattr(tm, 'team_names', {}).get(tm.batting_team, 'TEAM ' + tm.batting_team.upper())}  •  INNINGS {tm.innings}",font=f1,fill="white")
    d.text((40,110),f"{tm.total[tm.batting_team]}/{tm.wickets[tm.batting_team]}",font=_font(86),fill="white")
    d.text((45,220),f"OVERS  {tm.legal_balls//6}.{tm.legal_balls%6} / {tm.overs}",font=f2,fill="white")
    d.text((45,300),"BATTING",font=f2,fill="#f4c95d")
    y=350
    display_batters = [tm.striker]
    if tm.non_striker and tm.non_striker != tm.striker:
        display_batters.append(tm.non_striker)
    for uid in display_batters:
        if uid:
            st=tm.batter_stats.get(uid,{"runs":0,"balls":0})
            name=tm.teams[tm.batting_team][uid].full_name[:24]
            d.text((45,y),f"{name}   {st['runs']} ({st['balls']})",font=f3,fill="white");y+=42
    out=io.BytesIO();im.save(out,format="PNG");out.seek(0);return out

async def team_publish_score(tm,context,first=False,force_image=False):
    """Publish the pinned live score using the manually configured Score media key."""
    caption = await team_score_caption(tm)
    kb = InlineKeyboardMarkup([[InlineKeyboardButton("🔄 Refresh Score", callback_data=f"teamrefresh:{tm.code}")]])
    has_score_media = bool(MEDIA.get("Score"))
    try:
        if not tm.live_message_id:
            if has_score_media:
                msg = await send_media(context.bot, tm.chat_id, "Score", caption, reply_markup=kb)
                tm.live_photo = bool(msg.photo or msg.video or msg.animation)
            else:
                msg = await context.bot.send_message(tm.chat_id, caption, parse_mode="HTML", reply_markup=kb)
                tm.live_photo = False
            tm.live_message_id = msg.message_id
            try:
                await context.bot.pin_chat_message(tm.chat_id, msg.message_id, disable_notification=True)
            except Exception:
                log.warning("Could not pin Team Mode live score")
            tm.last_update_ball = tm.legal_balls
        elif tm.legal_balls - tm.last_update_ball >= 3 or force_image:
            if getattr(tm, "live_photo", False):
                await context.bot.edit_message_caption(
                    chat_id=tm.chat_id, message_id=tm.live_message_id,
                    caption=caption, parse_mode="HTML", reply_markup=kb
                )
            else:
                await context.bot.edit_message_text(
                    chat_id=tm.chat_id, message_id=tm.live_message_id,
                    text=caption, parse_mode="HTML", reply_markup=kb
                )
            tm.last_update_ball = tm.legal_balls
    except Exception:
        log.exception("Team score update failed")
        if not tm.live_message_id:
            msg = await context.bot.send_message(tm.chat_id, caption, parse_mode="HTML", reply_markup=kb)
            tm.live_message_id = msg.message_id
            tm.live_photo = False

async def team_refresh_callback(update,context):
    q=update.callback_query;await q.answer()
    tm=TEAM_MATCHES.get(q.message.chat_id)
    if tm and tm.code==q.data.split(":",1)[1]: await team_publish_score(tm,context,force_image=True)

def test_batter_state(stats):
    stats.setdefault("hearts", 3)
    stats.setdefault("loft_progress", 0)
    stats.setdefault("loft_unlocked", False)
    stats.setdefault("zero_used_over", 0)
    stats.setdefault("heart_50", False)
    stats.setdefault("heart_100", False)
    return stats

def team_media_key(tm, key):
    if tm.match_mode != "test":
        return key
    mapping = {"Striker":"test_striker", "NonStriker":"test_nonstriker", "new_batter":"test_newbatter",
               "1run":"test_1", "2runs":"test_2", "3runs":"test_3", "4runs":"test_4", "5runs":"test_5", "6runs":"test_6", "dot":"test_0"}
    return mapping.get(key, key)

async def announce_powerplay_over(tm, context):
    if tm.match_mode != "powerplay": return
    over = tm.legal_balls // 6 + 1
    if over == tm.powerplay_announced_over: return
    if over in (1, 3):
        caption = (f"⚡ <b>OVER {over} IS ABOUT TO BEGIN</b>\n\n🟢 <b>BATTING POWERPLAY</b>\n"
                   "📖 Powerplay Rule: The bowling side can use deliveries 4, 5 or 6 a maximum of 2 times during this over. "
                   "After both chances are used, only deliveries 1, 2 or 3 will be allowed for the remainder of the over.")
    elif over in (2, 4):
        caption = (f"⚡ <b>OVER {over} IS ABOUT TO BEGIN</b>\n\n🔴 <b>BOWLING POWERPLAY</b>\n"
                   "📖 Powerplay Rule: The bowling side can use deliveries 1, 2 or 3 a maximum of 2 times during this over. "
                   "After both chances are used, only deliveries 4, 5 or 6 will be allowed for the remainder of the over.")
    elif over == 5:
        caption = ("✅ <b>OVER 4 COMPLETE</b>\n\n🔴 <b>BOWLING POWERPLAY HAS ENDED.</b>\n\n"
                   "➡️ <b>NEXT: OVER 5</b>\n⚪ <b>NORMAL POWERPLAY</b>\n"
                   "📖 What happens: The special Powerplay band restriction is OFF for this over. "
                   "Standard Normal Mode bowling rules apply across 1-6.")
    else:
        return
    tm.powerplay_announced_over = over
    await context.bot.send_message(tm.chat_id, caption, parse_mode="HTML")

async def team_next_delivery(tm,context):
    if tm.phase!="live": return
    await announce_powerplay_over(tm, context)
    if tm.legal_balls>=tm.overs*6 or tm.wickets[tm.batting_team]>=max(1,len(tm.teams[tm.batting_team])-1):
        await team_end_innings(tm,context); return
    tm.delivery=None
    bowler=tm.teams[tm.bowling_team].get(tm.bowler)
    batter=tm.teams[tm.batting_team].get(tm.striker)
    if not bowler or not batter: return
    if tm.striker is None or tm.non_striker is None:
        return
    tm.team_turn_id += 1
    PENDING_TEAM_DM[bowler.id] = (tm.chat_id, tm.code, tm.team_turn_id)
    dm_url = "https://t.me/SpideyCricketBot"
    over = f"{tm.legal_balls//6}.{tm.legal_balls%6}"
    status = (f"📡 <b>MATCH STATUS</b>\n\n🏏 On Strike: {mention(tm.striker,batter.full_name)} ({tm.batter_stats.get(tm.striker,{}).get('runs',0)} off {tm.batter_stats.get(tm.striker,{}).get('balls',0)})\n"
              f"🎯 Bowling: {mention(tm.bowler,bowler.full_name)} (Over: {over})\n\n⚡ {mention(tm.bowler,bowler.full_name)}, your next delivery is waiting!\n📩 Head to your DM and make your move! 🥎")
    kb = InlineKeyboardMarkup([[InlineKeyboardButton("📩 OPEN BOT DM", url=dm_url)]])
    await send_media(context.bot, tm.chat_id, "runup", status, reply_markup=kb)
    allowed_numbers = (1,2,3)
    if tm.match_mode == "test":
        bst = test_batter_state(tm.batter_stats.setdefault(tm.striker, {"runs":0,"balls":0,"out":False,"recent":[],"fours":0,"sixes":0}))
        allowed_numbers = (1,2,3,4,5,6) if bst.get("loft_unlocked") else (1,2,3)
    else:
        allowed_numbers = (1,2,3,4,5,6)
    dm_rows = [ [InlineKeyboardButton(str(n), callback_data=f"teamdelivery:{n}:{tm.code}:{tm.team_turn_id}") for n in allowed_numbers[:3]] ]
    if len(allowed_numbers) > 3:
        dm_rows.append([InlineKeyboardButton(str(n), callback_data=f"teamdelivery:{n}:{tm.code}:{tm.team_turn_id}") for n in allowed_numbers[3:]])
    dm_kb = InlineKeyboardMarkup(dm_rows)
    context.job_queue.run_once(team_timeout_job, 50, data={"chat_id": tm.chat_id, "code": tm.code, "turn": tm.team_turn_id, "phase": "bowler"}, name=f"team-{tm.chat_id}-{tm.team_turn_id}-timeout")
    try:
        batter_stats = tm.batter_stats.get(tm.striker, {})
        recent = batter_stats.get("recent", [])[-3:]
        dm_text = (
            "📡 <b>LIVE MATCH UPDATE</b>\n\n"
            f"🏏 <b>Batter: {esc(batter.full_name)} ({batter_stats.get('runs', 0)}({batter_stats.get('balls', 0)}*)</b>\n"
            f"🔥 <b>Recent Form: {' • '.join(map(str, recent)) or '—'}</b>\n\n"
            f"🥎 <b>Over: {over} balls</b>\n\n"
            f"<b>Your turn: choose a delivery ({'1–6' if len(allowed_numbers) == 6 else '1–3'}) below or type it here.</b>"
        )
        await context.bot.send_message(bowler.id, dm_text, parse_mode="HTML", reply_markup=dm_kb)
    except Exception:
        await context.bot.send_message(tm.chat_id, f"⚠️ {mention(bowler.id,bowler.full_name)}, open the bot DM and press Start before bowling.", parse_mode="HTML")

async def team_accept_delivery(tm, context, bowler_id, number, turn_id=None, source_message=None, bowler_confirmation=None):
    pending = PENDING_TEAM_DM.get(bowler_id)
    if not pending or pending[0] != tm.chat_id or pending[1] != tm.code:
        return
    if turn_id is not None and pending[2] != turn_id: return
    if tm.phase != "live" or tm.bowler != bowler_id: return
    if tm.match_mode == "test":
        current_batter = test_batter_state(tm.batter_stats.setdefault(tm.striker, {"runs":0,"balls":0,"out":False,"recent":[],"fours":0,"sixes":0}))
        if not current_batter.get("loft_unlocked") and number > 3:
            if source_message: await source_message.reply_text("🚫 Loft shots are locked. Only 1, 2 and 3 are available until the batter survives 10 legal balls.")
            return
    if tm.match_mode == "powerplay":
        over_number = tm.legal_balls // 6 + 1
        used_high = sum(tm.over_delivery_counts.get(n, 0) for n in (4,5,6))
        used_low = sum(tm.over_delivery_counts.get(n, 0) for n in (1,2,3))
        if over_number in (1,3) and number in (4,5,6) and used_high >= 2:
            if source_message: await source_message.reply_text("⚠️ Batting Powerplay limit reached. Only 1, 2 or 3 are allowed for the remaining balls of this over.")
            return
        if over_number in (2,4) and number in (1,2,3) and used_low >= 2:
            if source_message: await source_message.reply_text("⚠️ Bowling Powerplay limit reached. Only 4, 5 or 6 are allowed for the remaining balls of this over.")
            return
    # On a genuine hat-trick opportunity, allow the same bowler to repeat
    # the delivery for the third consecutive wicket attempt. The exception is
    # limited to the bowler who already took the previous two wickets.
    hat_trick_ball = (tm.wicket_streak == 2 and tm.hat_trick_bowler == bowler_id)
    if tm.last_delivery == number and tm.consecutive_delivery_count >= 2 and not hat_trick_ball:
        if source_message: await source_message.reply_text("⚠️ Anti-Spam Filter is activated. You cannot bowl the same delivery more than 2 times consecutively. Choose a different delivery.")
        return
    if tm.over_delivery_counts.get(number,0) >= 3:
        if source_message: await source_message.reply_text("This delivery cannot be used more than 3 times in one over.")
        return
    # Claim only after all rule checks pass; invalid choices can be retried.
    lock = getattr(tm, "_spidey_action_lock", None)
    if lock is None:
        lock = asyncio.Lock(); tm._spidey_action_lock = lock
    async with lock:
        pending_now = PENDING_TEAM_DM.get(bowler_id)
        claim = (tm.code, pending_now[2] if pending_now else None, "team-bowl")
        if getattr(tm, "_spidey_delivery_token", None) == claim:
            return
        if not pending_now or pending_now[0] != tm.chat_id or pending_now[1] != tm.code or (turn_id is not None and pending_now[2] != turn_id) or tm.phase != "live" or tm.bowler != bowler_id:
            return
        tm._spidey_delivery_token = claim
    for job in context.job_queue.jobs():
        if job.name == f"team-{tm.chat_id}-{tm.team_turn_id}-timeout": job.schedule_removal()
    tm.delivery = number
    tm.over_delivery_counts[number] = tm.over_delivery_counts.get(number,0)+1
    if tm.last_delivery == number: tm.consecutive_delivery_count += 1
    else: tm.last_delivery = number; tm.consecutive_delivery_count = 1
    PENDING_TEAM_DM.pop(bowler_id,None)
    batter = tm.teams[tm.batting_team][tm.striker]
    context.job_queue.run_once(team_timeout_job, 50, data={"chat_id": tm.chat_id, "code": tm.code, "turn": tm.team_turn_id, "phase": "batter"}, name=f"team-{tm.chat_id}-{tm.team_turn_id}-timeout")
    prompt = await send_media(
        context.bot, tm.chat_id, "stance",
        f"🚨 <b>DELIVERY INCOMING! 🥎</b>\n\n"
        f"🏏 — {mention(tm.striker, batter.full_name)}, you're on strike!\n"
        + ("🎩 <b>HAT-TRICK BALL!</b> The bowler has taken 2 consecutive wickets.\n🔥 Anti-spam restriction is lifted for this delivery — can they complete the hat-trick?\n\n" if tm.wicket_streak == 2 and tm.hat_trick_bowler == tm.bowler else "")
        + "🎯 Pick your shot — send a number (0–6)!"
    )
    if prompt:
        group_link = chat_message_link(tm.chat_id, prompt.message_id)
        back_kb = InlineKeyboardMarkup([[InlineKeyboardButton("↩️ BACK TO GROUP", url=group_link)]])
        confirmation = (
            f"✅ <b>Ball Delivered : {tm.delivery} !</b>\n\n"
            "🏃 <b>Great delivery! Head back to the group and see what happens! 🎯🍿</b>"
        )
        try:
            if bowler_confirmation:
                await bowler_confirmation.edit_text(confirmation, parse_mode="HTML", reply_markup=back_kb)
            elif source_message:
                await source_message.reply_text(confirmation, parse_mode="HTML", reply_markup=back_kb)
            else:
                await context.bot.send_message(bowler_id, confirmation, parse_mode="HTML", reply_markup=back_kb)
        except Exception:
            log.exception("Could not send Team Mode Back to Group confirmation")

async def team_timeout_job(context):
    data=context.job.data; tm=TEAM_MATCHES.get(data["chat_id"])
    if not tm or tm.code!=data["code"] or tm.team_turn_id!=data["turn"] or tm.phase!="live": return
    if data["phase"]=="bowler" and tm.delivery is None:
        bowler=tm.teams[tm.bowling_team].get(tm.bowler)
        cap_id=tm.captains.get(tm.bowling_team)
        tm.total[tm.batting_team]+=6
        batter_stats=tm.batter_stats.setdefault(tm.striker,{"runs":0,"balls":0,"out":False,"recent":[],"fours":0,"sixes":0})
        batter_stats["runs"]+=6
        team_match_batter(tm,tm.striker)["runs"] += 6
        team_record_bowler_ball(tm,tm.bowler,runs=6,legal=False)
        batter_stats["recent"].append("6")
        batter_stats["recent"]=batter_stats["recent"][-5:]
        bs=tm.bowler_stats.setdefault(tm.bowler,{"runs":0,"wickets":0,"balls":0,"dots":0})
        bs["runs"]+=6
        PENDING_TEAM_DM.pop(tm.bowler,None)
        await context.bot.send_message(tm.chat_id, "⏰ <b>BOWLER TIMEOUT!</b>\n\n⚠️ The bowler failed to respond in time.\n➕ 6 Penalty Runs awarded to the batting team!\n\n"+f"👑 Captain: — {mention(cap_id,tm.teams[tm.bowling_team][cap_id].full_name)}, please send your next bowler using /bowling NUMBER.\n\n🏏 Waiting for the next bowler...", parse_mode="HTML")
        tm.last_over_bowler=tm.bowler
        tm.bowler=None
        await team_publish_score(tm,context,force_image=True)
        if tm.match_mode == "test" and tm.innings == 4 and tm.total[tm.batting_team] >= tm.target:
            await team_end_innings(tm, context)
            return
        if tm.innings == 2 and tm.match_mode != "test" and tm.total[tm.batting_team] >= tm.target:
            await team_finish_match(tm,context)
            return
        if tm.legal_balls>=tm.overs*6 or tm.wickets[tm.batting_team]>=max(1,len(tm.teams[tm.batting_team])-1):
            await team_end_innings(tm,context)
            return
    elif data["phase"]=="batter" and tm.delivery is not None:
        uid=tm.striker; player=tm.teams[tm.batting_team].get(uid)
        tm.wickets[tm.batting_team]+=1
        st=tm.batter_stats.setdefault(uid,{"runs":0,"balls":0,"out":False,"recent":[],"fours":0,"sixes":0}); st["out"]=True; st["balls"]+=1
        bs=tm.bowler_stats.setdefault(tm.bowler,{"runs":0,"wickets":0,"balls":0,"dots":0}); bs["wickets"]+=1; bs["balls"]+=1
        team_match_batter(tm,uid)["balls"] += 1
        team_match_batter(tm,uid)["outs"] += 1
        team_record_bowler_ball(tm,tm.bowler,wicket=True,legal=True)
        tm.legal_balls+=1
        tm.delivery=None; tm.striker=None
        cap_id=tm.captains.get(tm.batting_team)
        PENDING_TEAM_DM.pop(tm.bowler,None)
        await context.bot.send_message(tm.chat_id, "⏰ <b>BATSMAN TIMEOUT!</b>\n\n⚠️ The batsman failed to respond in time.\n❌ OUT! The batsman has been dismissed due to timeout!\n\n"+f"👑 Captain: — {mention(cap_id,tm.teams[tm.batting_team][cap_id].full_name)}, please send your next batter using /batting NUMBER.\n\n🏏 Waiting for the new batter...", parse_mode="HTML")
        await send_media(context.bot, tm.chat_id, "duck" if st["runs"] == 0 else "wicket", f"{'🦆 <b>DUCK!</b>' if st['runs'] == 0 else '🚨 <b>WICKET!</b>'}\n{mention(uid,player.full_name)} dismissed on timeout.")
        await team_publish_score(tm,context,force_image=True)
        if ((tm.innings == 4 and tm.match_mode == "test") or (tm.innings == 2 and tm.match_mode != "test")) and tm.total[tm.batting_team]>=tm.target:
            await team_finish_match(tm,context)
            return
        if tm.legal_balls % 6 == 0:
            tm.last_over_bowler=tm.bowler
            tm.bowler=None
            if tm.non_striker is not None:
                tm.striker,tm.non_striker=tm.non_striker,None
                tm.awaiting_new_batter_at_non_striker = True
            tm.over_delivery_counts={};tm.last_delivery=None;tm.consecutive_delivery_count=0
        if tm.wickets[tm.batting_team] >= max(1,len(tm.teams[tm.batting_team])-1) or tm.legal_balls>=tm.overs*6:
            await team_end_innings(tm,context)
            return

async def team_shot_callback(update, context):
    q = update.callback_query
    tm = TEAM_MATCHES.get(q.message.chat_id) if q.message else None
    if not tm:
        await q.answer("This batting turn has expired.", show_alert=True); return
    lock = getattr(tm, "_spidey_action_lock", None)
    if lock is None:
        lock = asyncio.Lock(); tm._spidey_action_lock = lock
    async with lock:
        token = (tm.code, tm.team_turn_id, tm.delivery, tm.striker)
        if tm.phase != "live" or tm.delivery is None or getattr(tm, "_spidey_scored_token", None) == token:
            await q.answer("This ball has already been played.", show_alert=True); return
        if q.from_user.id != tm.striker:
            await q.answer("Only the striker can play this shot.", show_alert=True); return
        tm._spidey_scored_token = token
    await _team_shot_callback_inner(update, context)

async def team_delivery_callback(update,context):
    q=update.callback_query
    try: _,num,code,turn = q.data.split(":")
    except ValueError: await q.answer(); return
    tm=TEAM_MATCHES.get(q.message.chat_id) if q.message.chat.type != ChatType.PRIVATE else next((m for m in TEAM_MATCHES.values() if m.code==code),None)
    if not tm or tm.code!=code:
        await q.answer("This bowling turn has expired.",show_alert=True);return
    if q.from_user.id!=tm.bowler:
        await q.answer("Only the selected bowler can bowl.",show_alert=True);return
    await q.answer()
    await team_accept_delivery(tm,context,q.from_user.id,int(num),int(turn),bowler_confirmation=q.message)

async def _team_shot_callback_inner(update,context):
    q=update.callback_query
    tm=TEAM_MATCHES.get(q.message.chat_id)
    if not tm or tm.code not in q.data or tm.phase!="live" or tm.delivery is None:
        await q.answer("This batting turn has expired.", show_alert=True); return
    if q.from_user.id!=tm.striker:
        await q.answer("Only the striker can play this shot.",show_alert=True);return
    await q.answer()
    try:
        shot=int(q.data.split(":")[1])
    except (ValueError, IndexError):
        return
    if not 0 <= shot <= 6:
        return

    delivery=tm.delivery
    striker=tm.striker
    bowler=tm.bowler
    batter=tm.teams[tm.batting_team].get(striker)
    if not batter:
        tm.delivery=None
        return
    st=tm.batter_stats.setdefault(striker,{"runs":0,"balls":0,"out":False,"recent":[],"fours":0,"sixes":0})
    bs=tm.bowler_stats.setdefault(bowler,{"runs":0,"wickets":0,"balls":0,"dots":0})
    st["balls"]+=1
    bs["balls"]+=1
    team_match_batter(tm, striker)["balls"] += 1
    current_over_number = tm.legal_balls // 6 + 1
    team_record_bowler_ball(tm, bowler, legal=True, over_number=current_over_number)
    tm.legal_balls+=1

    wicket=False
    silent_dot_wicket=False
    test_mode = tm.match_mode == "test"
    if test_mode:
        test_batter_state(st)
        # In Test Mode, an exact match costs a lifeline rather than an immediate wicket.
        if shot == delivery:
            lost = 2 if shot in (4,5,6) and st.get("loft_unlocked") else 1
            st["hearts"] = max(0, st.get("hearts", 3) - lost)
            await send_media(context.bot, tm.chat_id, team_media_key(tm, f"{shot}runs" if shot else "dot"),
                f"🎯 <b>EXACT MATCH — {shot} HIT{'S' if lost != 1 else ''}!</b>\n💔 {lost} lifeline{'s' if lost != 1 else ''} lost.")
            await context.bot.send_message(tm.chat_id,
                f"💔 <b>HIT! {lost} lifeline{'s' if lost != 1 else ''} lost.</b>\n"
                f"❤️ Hearts remaining: <b>{st['hearts']}/{'4' if st.get('heart_100') else '3'}</b>", parse_mode="HTML")
            if st["hearts"] <= 0:
                wicket=True
        else:
            runs=shot
            previous_batter_runs = st["runs"]
            # Only one zero per over is free; each further zero costs a heart.
            if runs == 0:
                if st.get("zero_used_over", 0) >= 1:
                    st["hearts"] = max(0, st.get("hearts", 3) - 1)
                    await context.bot.send_message(tm.chat_id, f"0️⃣ <b>SECOND ZERO THIS OVER!</b>\n💔 1 lifeline lost. ❤️ {st['hearts']}/{'4' if st.get('heart_100') else '3'}", parse_mode="HTML")
                    if st["hearts"] <= 0: wicket=True
                st["zero_used_over"] = st.get("zero_used_over", 0) + 1
                bs["dots"] = bs.get("dots",0)+1
            else:
                st["zero_used_over"] = st.get("zero_used_over",0)
            st["runs"] += runs
            tm.total[tm.batting_team] += runs
            bs["runs"] += runs
            agg_batter=team_match_batter(tm,striker); agg_batter["runs"] += runs
            team_record_bowler_ball(tm,bowler,runs=runs,legal=False,over_number=current_over_number)
            if runs == 4: agg_batter["fours"] += 1; st["fours"] = st.get("fours",0)+1
            elif runs == 6: agg_batter["sixes"] += 1; st["sixes"] = st.get("sixes",0)+1
            st.setdefault("recent",[]).append(str(runs)); st["recent"] = st["recent"][-5:]
            await send_media(context.bot, tm.chat_id, team_media_key(tm, f"{runs}runs" if runs else "dot"),
                f"🏏 <b>Batter hit: {runs}!</b>\n{random.choice(RUN_COMMENTARY.get(runs,[f'{runs} runs!'])) if runs else 'A dot ball!'}\n\n👤 {mention(striker,batter.full_name)}: {st['runs']} ({st['balls']})!",
                reply_to_message_id=getattr(q.message,"message_id",None))
            if runs:
                await check_team_batting_milestone(tm,batter,st,previous_batter_runs,context)
                if runs in (1,3,5) and tm.non_striker is not None and tm.non_striker != tm.striker:
                    previous_striker = tm.striker
                    tm.striker,tm.non_striker=tm.non_striker,tm.striker
                    new_striker = tm.teams[tm.batting_team].get(tm.striker)
                    previous_batter = tm.teams[tm.batting_team].get(previous_striker)
                    if new_striker and previous_batter:
                        await context.bot.send_message(
                            tm.chat_id,
                            f"🔄 <b>STRIKE ROTATED!</b>\n"
                            f"🏏 {mention(tm.striker, new_striker.full_name)} is now on strike!",
                            parse_mode="HTML"
                        )
            # Loft/heart progress is handled below for every survived legal ball,
            # including a matching delivery that costs a heart but does not dismiss the batter.
            if wicket:
                st["out"] = True
                tm.wickets[tm.batting_team] += 1
                bs["wickets"] += 1
                team_match_batter(tm,striker)["outs"] += 1
                team_record_bowler_ball(tm,bowler,wicket=True,legal=False,over_number=current_over_number)
        # A loft shot consumes the current unlock and restarts progress at zero.
        if not wicket and shot in (4,5,6) and st.get("loft_unlocked"):
            st["loft_unlocked"] = False
            st["loft_progress"] = 0
            await context.bot.send_message(tm.chat_id, "🔒 <b>LOFT SHOTS LOCKED!</b>\nYour loft progress has restarted from 0.", parse_mode="HTML")
        elif not wicket and not st.get("loft_unlocked"):
            st["loft_progress"] = st.get("loft_progress",0) + 1
            if st["loft_progress"] >= 10:
                st["loft_progress"] = 0
                st["loft_unlocked"] = True
                max_hearts = 4 if st.get("heart_100") else 3
                st["hearts"] = min(max_hearts, st.get("hearts",3)+1)
                await context.bot.send_message(tm.chat_id,
                    f"💗 <b>10 BALLS SURVIVED! +1 heart restored.</b> ❤️ {st['hearts']}/{max_hearts}\n\n"
                    "🚀 <b>LOFT UNLOCKED!</b> Ten legal balls survived. Loft shots 4–6 are now available!", parse_mode="HTML")
        # Milestone restoration applies per batter and independently in every innings.
        if not wicket:
            if not st.get("heart_50") and st["runs"] >= 50:
                st["heart_50"] = True
                st["hearts"] = min(3, st.get("hearts",3)+2)
                await context.bot.send_message(tm.chat_id, f"5️⃣0️⃣ <b>50 RUNS! Up to 2 hearts restored.</b> ❤️ {st['hearts']}/3", parse_mode="HTML")
            if not st.get("heart_100") and st["runs"] >= 100:
                st["heart_100"] = True
                st["hearts"] = 4
                await context.bot.send_message(tm.chat_id, "1️⃣0️⃣0️⃣ <b>CENTURY! Full heart restoration + 1 bonus heart!</b> ❤️ 4/4", parse_mode="HTML")
    elif shot==delivery:
        wicket=True
        tm.wickets[tm.batting_team]+=1
        bs["wickets"]+=1
        st["out"]=True
        team_match_batter(tm,striker)["outs"] += 1
        team_record_bowler_ball(tm,bowler,wicket=True,legal=False,over_number=current_over_number)
        PENDING_TEAM_DM.pop(bowler,None)
        fielders=list(tm.teams[tm.bowling_team].values())
        dismissal=random.choice(["caught","run out"])
        fielder=random.choice(fielders) if fielders else None
        wicket_key = "duck" if st["runs"] == 0 else "wicket"
        wicket_caption = (("🦆 <b>DUCK! OUT WITHOUT SCORING!</b> 🦆\n\n" if st["runs"] == 0 else "🔴 <b>WICKET!</b>\n\n") +
            f"🏏 <b>Batter's Shot: {shot}</b>\n\n{random.choice(WICKET_COMMENTARY)}\n"
            f"💥 <b>{mention(striker,batter.full_name)} departs for {st['runs']} runs ({st['balls']} balls)!</b>")
        await send_media(context.bot,tm.chat_id,wicket_key,wicket_caption,reply_to_message_id=getattr(q.message,"message_id",None))
        extra_caption=wicket_fielder_caption(dismissal,fielder)
        if extra_caption: await context.bot.send_message(tm.chat_id,extra_caption,parse_mode="HTML")
    else:
        runs=shot
        previous_batter_runs = st["runs"]
        st["runs"]+=runs
        tm.total[tm.batting_team]+=runs
        bs["runs"]+=runs
        agg_batter=team_match_batter(tm,striker); agg_batter["runs"]+=runs
        team_record_bowler_ball(tm,bowler,runs=runs,legal=False,over_number=current_over_number)
        if runs==4: agg_batter["fours"]+=1; st["fours"]=st.get("fours",0)+1
        elif runs==6: agg_batter["sixes"]+=1; st["sixes"]=st.get("sixes",0)+1
        st.setdefault("recent",[]).append(str(runs)); st["recent"]=st["recent"][-5:]
        if runs==0:
            bs["dots"]=bs.get("dots",0)+1
            tm.zero_streak[striker]=tm.zero_streak.get(striker,0)+1
            if tm.zero_streak[striker]>=4:
                wicket=True; silent_dot_wicket=True
                tm.wickets[tm.batting_team]+=1; bs["wickets"]+=1; st["out"]=True
                team_match_batter(tm,striker)["outs"] += 1
                team_record_bowler_ball(tm,bowler,wicket=True,legal=False,over_number=current_over_number)
            else:
                await send_media(context.bot,tm.chat_id,"dot", f"🏏 <b>Batter beat: 0!</b>\n😈 Beaten! The bowler wins this battle!\n\n👤 {mention(striker,batter.full_name)}: {st['runs']} ({st['balls']})!", reply_to_message_id=getattr(q.message,"message_id",None))
        else:
            tm.zero_streak[striker]=0
            key="1run" if runs==1 else f"{runs}runs"
            await send_media(context.bot,tm.chat_id,key, f"🏏 <b>Batter hit: {runs}!</b>\n{random.choice(RUN_COMMENTARY.get(runs,[f'{runs} runs!']))}\n\n🏃 Great shot! — {mention(striker,batter.full_name)}: {st['runs']} ({st['balls']})!", reply_to_message_id=getattr(q.message,"message_id",None))
            await check_team_batting_milestone(tm, batter, st, previous_batter_runs, context)
            if runs in (1,3,5) and tm.non_striker is not None and tm.non_striker != tm.striker:
                previous_striker = tm.striker
                tm.striker,tm.non_striker=tm.non_striker,tm.striker
                new_striker = tm.teams[tm.batting_team].get(tm.striker)
                previous_batter = tm.teams[tm.batting_team].get(previous_striker)
                if new_striker and previous_batter:
                    await context.bot.send_message(
                        tm.chat_id,
                        f"🔄 <b>STRIKE ROTATED!</b>\n"
                        f"🏏 {mention(tm.striker, new_striker.full_name)} is now on strike!",
                        parse_mode="HTML"
                    )
    if wicket:
        if test_mode and not st.get("out"):
            st["out"] = True
            tm.wickets[tm.batting_team] += 1
            bs["wickets"] += 1
            team_match_batter(tm, striker)["outs"] += 1
            team_record_bowler_ball(tm, bowler, wicket=True, legal=False, over_number=current_over_number)
            await send_media(context.bot, tm.chat_id, "duck" if st.get("runs", 0) == 0 else "wicket",
                f"💔 <b>ALL LIFELINES LOST — WICKET!</b>\n🏏 {mention(striker, batter.full_name)} is out after losing the final heart.")
        remaining=[u for u in tm.teams[tm.batting_team]
                   if not tm.batter_stats.get(u,{}).get("out") and u not in (striker,tm.non_striker)]
        tm.striker=None
        if len(remaining) == 1:
            # The final available batter is auto-selected; regular replacements
            # continue to use the existing captain /batting selection flow.
            next_uid = remaining[0]
            tm.striker = next_uid
            tm.batter_stats.setdefault(next_uid, {"runs":0,"balls":0,"out":False,"recent":[],"fours":0,"sixes":0})
            incoming = tm.teams[tm.batting_team][next_uid]
            await send_media(context.bot, tm.chat_id, team_media_key(tm, "new_batter"),
                f"🏏 <b>{mention(incoming.id, incoming.full_name)} — LAST BATTER!</b>\n\n🔥 {mention(incoming.id, incoming.full_name)}, you're the final batter. Take your place on strike!")

    # Hat-trick tracking applies to every Team Mode, including Test Mode.
    if wicket:
        if tm.hat_trick_bowler == bowler:
            tm.wicket_streak += 1
        else:
            tm.hat_trick_bowler = bowler
            tm.wicket_streak = 1
        if tm.wicket_streak == 3:
            tm.hat_tricks[bowler] = tm.hat_tricks.get(bowler, 0) + 1
            bowler_user = tm.teams[tm.bowling_team].get(bowler)
            bowler_name = bowler_user.full_name if bowler_user else "The bowler"
            await send_media(
                context.bot, tm.chat_id, "hattrick",
                f"🎩 <b>HAT-TRICK!</b> 🎩\n\n🔥 {mention(bowler, bowler_name)} takes <b>3 wickets in 3 consecutive deliveries</b>!\n🏏 What a bowling performance!"
            )
    else:
        tm.wicket_streak = 0
        tm.hat_trick_bowler = None
        tm.test_wicket_streak = 0
        tm.test_hat_trick_bowler = None

    tm.delivery=None
    if tm.legal_balls % 6 == 0:
        tm.last_over_bowler = tm.bowler
        tm.bowler = None
        if tm.striker is not None and tm.non_striker is None and len([u for u in tm.teams[tm.batting_team] if not tm.batter_stats.get(u,{}).get("out")]) == 1:
            tm.non_striker = tm.striker
        if tm.striker is None and tm.non_striker is not None:
            # A wicket on the last ball: surviving batter moves to striker's end;
            # the incoming batter will be selected at the non-striker's end.
            tm.striker, tm.non_striker = tm.non_striker, None
            tm.awaiting_new_batter_at_non_striker = True
        elif tm.striker is not None and tm.non_striker is not None:
            tm.striker,tm.non_striker=tm.non_striker,tm.striker
        tm.over_delivery_counts={}
        if tm.match_mode == "test":
            for _uid, _stats in tm.batter_stats.items(): _stats["zero_used_over"] = 0
        tm.last_delivery=None
        tm.consecutive_delivery_count=0
        await context.bot.send_message(
            tm.chat_id,
            f"📢 <b>Over complete:</b> {tm.total[tm.batting_team]}/{tm.wickets[tm.batting_team]}.",
            parse_mode="HTML"
        )

    if tm.match_mode == "test" and tm.innings == 4 and tm.total[tm.batting_team] >= tm.target:
        await team_publish_score(tm, context)
        await team_end_innings(tm, context)
        return
    if tm.innings == 2 and tm.match_mode != "test" and tm.total[tm.batting_team] >= tm.target:
        tm.innings_balls[tm.batting_team] = tm.legal_balls
        await context.bot.send_message(tm.chat_id,team_innings_scorecard(tm,tm.batting_team),parse_mode="HTML")
        await team_finish_match(tm,context)
        return

    await team_publish_score(tm,context)
    if tm.legal_balls>=tm.overs*6 or tm.wickets[tm.batting_team]>=max(1,len(tm.teams[tm.batting_team])-1):
        await team_end_innings(tm,context)
        return
    if tm.striker is None:
        return  # Wait for captain to select the replacement batter.
    await team_next_delivery(tm,context)

def team_innings_scorecard(tm, side):
    rows=[]
    for uid, player in tm.teams[side].items():
        st=tm.batter_stats.get(uid)
        if st:
            status="Out" if st.get("out") else "Not out"
            sr=(st.get("runs",0)*100/st.get("balls",0)) if st.get("balls",0) else 0.0
            hearts = f" · ❤️ {st.get('hearts',3)}/{4 if st.get('heart_100') else 3}" if tm.match_mode == "test" else ""
            rows.append(
                f"— {esc(player.full_name)} {st.get('runs',0)} ({st.get('balls',0)}b) · {status}{hearts} | SR {sr:.1f}\n"
                f"4️⃣ {st.get('fours',0)}  •  6️⃣ {st.get('sixes',0)}"
            )
    team_label = getattr(tm, "team_names", {}).get(side, f"TEAM {side.upper()}")
    balls = tm.legal_balls if side == tm.batting_team else tm.innings_balls.get(side, 0)
    return (f"📋 <b>{esc(team_label)} SCORECARD</b>\n\n"
            f"🏏 <b>{tm.total[side]}/{tm.wickets[side]}</b> | {balls//6}.{balls%6} Overs\n\n"
            + ("\n\n".join(rows) if rows else "No batting figures recorded."))

async def team_end_innings(tm,context):
    tm.innings_balls[tm.batting_team] = tm.legal_balls
    side = tm.batting_team
    runs = tm.total[side]
    wickets = tm.wickets[side]
    balls = tm.legal_balls
    score_entry = {"innings": tm.innings, "side": side, "runs": runs, "wickets": wickets, "balls": balls}
    if tm.match_mode == "test":
        tm.innings_scores.append(score_entry)
        label = getattr(tm, "team_names", {}).get(side, f"TEAM {side.upper()}")
        ordinal = {1:"FIRST",2:"SECOND",3:"THIRD",4:"FOURTH"}[tm.innings]
        lines = [f"🏁 <b>{ordinal} INNINGS COMPLETE!</b>", "", f"🏏 <b>{esc(label)} — {ordinal.title()} Innings</b>",
                 f"📊 Final Score: <b>{runs}/{wickets}</b>", f"⚾ Overs: <b>{balls//6}.{balls%6}</b>"]
        if tm.innings == 2:
            a1, b1 = tm.innings_scores[0]["runs"], tm.innings_scores[1]["runs"]
            first_side = tm.innings_scores[0]["side"]
            lead_side = first_side if a1 >= b1 else side
            lead = abs(a1-b1)
            lines += ["", f"📈 <b>{esc(getattr(tm, 'team_names', {}).get(lead_side, lead_side.upper()))} leads by {lead} runs.</b>", "", "➡️ <b>NEXT: THIRD INNINGS</b>"]
        elif tm.innings == 3:
            first_side = tm.innings_scores[0]["side"]
            other_side = "b" if first_side == "a" else "a"
            first_total = sum(x["runs"] for x in tm.innings_scores if x["side"] == first_side)
            other_total = sum(x["runs"] for x in tm.innings_scores if x["side"] == other_side)
            tm.target = max(1, first_total - other_total + 1)
            lines += ["", f"🎯 <b>FOURTH INNINGS TARGET: {tm.target} runs</b>", "", "➡️ <b>NEXT: FOURTH INNINGS</b>"]
        else:
            first_side = tm.innings_scores[0]["side"]
            other_side = "b" if first_side == "a" else "a"
            first_total = sum(x["runs"] for x in tm.innings_scores if x["side"] == first_side)
            other_total = sum(x["runs"] for x in tm.innings_scores if x["side"] == other_side)
            if runs >= tm.target:
                result = f"🏆 {esc(getattr(tm, 'team_names', {}).get(side, side.upper()))} won by {max(0, len(tm.teams[side])-1-wickets)} wickets!"
            elif first_total > other_total:
                result = f"🏆 {esc(getattr(tm, 'team_names', {}).get(first_side, first_side.upper()))} won by {max(0, first_total-other_total-runs)} runs!"
            elif other_total + runs > first_total:
                result = f"🏆 {esc(getattr(tm, 'team_names', {}).get(other_side, other_side.upper()))} won by {other_total + runs - first_total} runs!"
            else:
                result = "🤝 Test match tied!"
            lines += ["", f"🏆 <b>RESULT: {result}</b>"]
        await context.bot.send_message(tm.chat_id, "\n".join(lines), parse_mode="HTML")
        await context.bot.send_message(tm.chat_id, team_innings_scorecard(tm, side), parse_mode="HTML")
        if tm.innings >= 4:
            await team_finish_match(tm,context); return
        tm.innings += 1
        tm.batting_team,tm.bowling_team = tm.bowling_team,tm.batting_team
        tm.total[tm.batting_team] = 0
        tm.wickets[tm.batting_team] = 0
        tm.phase="lineup";tm.striker=None;tm.non_striker=None;tm.bowler=None;tm.selected_openers=[];tm.legal_balls=0
        tm.batting_lineup_locked=False;tm.awaiting_new_batter_at_non_striker=False
        tm.batter_stats={};tm.bowler_stats={};tm.zero_streak={}
        tm.last_update_ball=0;tm.over_delivery_counts={};tm.last_delivery=None;tm.consecutive_delivery_count=0
        tm.powerplay_announced_over=0
        tm.test_wicket_streak=0; tm.test_hat_trick_bowler=None; tm.wicket_streak=0; tm.hat_trick_bowler=None
        await send_media(context.bot, tm.chat_id, "batting_squad", f"🏏 <b>{tm.innings}{'ND' if tm.innings==2 else 'RD' if tm.innings==3 else 'TH'} INNINGS LINEUP</b>\n" + team_lineup_text(tm))
        return

    if tm.innings == 1:
        await context.bot.send_message(tm.chat_id,team_innings_scorecard(tm,side),parse_mode="HTML")
        tm.target=runs+1
        team_label=getattr(tm,"team_names",{}).get(side,f"TEAM {side.upper()}")
        await send_media(context.bot,tm.chat_id,"innings_break",f"🏁 <b>1ST INNINGS COMPLETE</b>\nTEAM — {team_label}: {runs}/{wickets}\n\n🔄 <b>INNINGS BREAK - 2ND INNINGS</b>\n🎯 Target: {tm.target}")
        tm.innings=2;tm.batting_team,tm.bowling_team=tm.bowling_team,tm.batting_team
        tm.phase="lineup";tm.striker=None;tm.non_striker=None;tm.bowler=None;tm.selected_openers=[];tm.legal_balls=0;tm.batting_lineup_locked=False;tm.awaiting_new_batter_at_non_striker=False
        tm.batter_stats={};tm.bowler_stats={};tm.zero_streak={};tm.last_update_ball=0;tm.over_delivery_counts={};tm.last_delivery=None;tm.consecutive_delivery_count=0
        tm.powerplay_announced_over=0
        await send_media(context.bot,tm.chat_id,"batting_squad","👉🏻 <b>2ND INNINGS LINEUP</b>\n"+team_lineup_text(tm))
    else:
        await context.bot.send_message(tm.chat_id,team_innings_scorecard(tm,side),parse_mode="HTML")
        await team_finish_match(tm,context)

async def team_second_innings_start(context):
    data=context.job.data;tm=TEAM_MATCHES.get(data["chat_id"])
    if not tm or tm.code!=data["code"] or tm.phase!="break":return
    tm.phase="lineup"
    for side in (tm.batting_team,tm.bowling_team):
        if tm.captains.get(side) not in tm.teams[side] and tm.teams[side]:tm.captains[side]=next(iter(tm.teams[side]))
    await send_media(context.bot, tm.chat_id, "batting_squad", "🏏 <b>2ND INNINGS LINEUP</b>\n"+team_lineup_text(tm)+"\n\nCaptains: select openers and bowler again.")

def team_final_scorecard_text(tm, side):
    team_label = getattr(tm, "team_names", {}).get(side, f"TEAM {side.upper()}")
    balls = tm.innings_balls.get(side, tm.legal_balls if side == tm.batting_team else 0)
    overs = f"{balls//6}.{balls%6}"
    rr = tm.total[side] * 6 / balls if balls else 0.0
    lines = [f"<b>{esc(team_label)} ({side.upper()}) SCORECARD: {tm.total[side]}/{tm.wickets[side]}</b>",
             f"└ ⏳ {overs} Ov • RR {rr:.2f}"]
    for player in tm.teams[side].values():
        bat = tm.match_batter_stats.get(player.id, {"runs":0,"balls":0,"fours":0,"sixes":0,"outs":0})
        bowl = tm.match_bowler_stats.get(player.id)
        sr = bat["runs"] * 100 / bat["balls"] if bat["balls"] else 0.0
        state_icon = "⏳" if bat.get("outs") or not bat.get("balls") else "🎯"
        lines.append("")
        lines.append(f"👤 {esc(player.full_name)} {state_icon}")
        lines.append(f"├ 🏏 {bat['runs']}({bat['balls']}) | SR {sr:.1f} | 4s {bat['fours']} | 6s {bat['sixes']}")
        if bowl and (bowl["balls"] or bowl["wickets"] or bowl["runs"]):
            eco = bowl["runs"] / (bowl["balls"] / 6) if bowl["balls"] else 0.0
            bov = f"{bowl['balls']//6}.{bowl['balls']%6}ov"
            lines.append(f"├ 🎳 {bowl['wickets']}W | {bowl['runs']}R | {bov} | Eco {eco:.1f}")
            over_rows = []
            for entry in sorted(bowl["overs"].values(), key=lambda x:(x["innings"],x["over"])):
                suffix = f" (I{entry['innings']})" if tm.innings > 1 and entry["innings"] > 1 else ""
                over_rows.append(f"Over {entry['over']}{suffix} | {entry['balls']//6}.{entry['balls']%6}ov | {entry['runs']}R | {entry['wickets']}W")
            lines.append("└ 📋 " + ("\n   └ ".join(over_rows) if over_rows else "No spell data"))
        else:
            lines.append("├ 🎳 No bowling data")
            lines.append("└ 📋 No spell data")
    return "\n".join(lines)

def make_team_scorecard(tm, result_line, winner_side):
    """Render Team Mode's final scorecard in the same Spidey theme as Solo."""
    W = 1600
    sides = ("a", "b")
    total_players = sum(len(tm.teams[side]) for side in sides)
    H = 420 + total_players * 88 + 100
    bg, red, accent = (12, 12, 16), (190, 0, 35), (235, 25, 55)
    white, pale = (255, 255, 255), (218, 218, 225)
    img = Image.new("RGB", (W, H), bg)
    d = ImageDraw.Draw(img)
    f_brand = _load_scorecard_font(30, "heading")
    f_title = _load_scorecard_font(66, "heading")
    f_head = _load_scorecard_font(29, "heading")
    f_name = _load_scorecard_font(22, "name")
    f_small = _load_scorecard_font(18, "regular")
    f_score = _load_scorecard_font(23, "stats")

    d.rounded_rectangle((45, 40, 1555, H-40), radius=38, fill=(24, 24, 29), outline=red, width=3)
    d.rounded_rectangle((75, 70, 1525, 250), radius=28, fill=red)
    d.text((115, 91), "♛  SPIDEY CRICKET BOT", font=f_brand, fill=white)
    d.text((115, 135), "MATCH SUMMARY", font=f_title, fill=white)
    _draw_scorecard_text(d, (115, 218), result_line.replace("🏆 ", ""), f_small, white)

    y = 290
    for side in sides:
        label = getattr(tm, "team_names", {}).get(side, f"TEAM {side.upper()}")
        balls = tm.innings_balls.get(side, tm.legal_balls if side == tm.batting_team else 0)
        overs = f"{balls//6}.{balls%6}"
        rr = tm.total[side] * 6 / balls if balls else 0.0
        is_winner = side == winner_side
        d.rounded_rectangle((90, y, 1510, y+64), radius=16,
                            fill=(255, 255, 255) if is_winner else (48, 48, 55))
        fg = bg if is_winner else white
        _draw_scorecard_text(d, (120, y+15), f"{label[:30]} ({side.upper()})", f_head, fg)
        d.text((900, y+17), f"{tm.total[side]}/{tm.wickets[side]}", font=f_score, fill=fg)
        d.text((1190, y+20), f"{overs} OV  •  RR {rr:.2f}", font=f_small, fill=fg)
        y += 82
        for player in tm.teams[side].values():
            bat = tm.match_batter_stats.get(player.id, {"runs":0,"balls":0,"fours":0,"sixes":0})
            bowl = tm.match_bowler_stats.get(player.id, {})
            sr = bat.get("runs",0) * 100 / bat.get("balls",0) if bat.get("balls",0) else 0.0
            bowl_balls = bowl.get("balls",0)
            bowl_overs = f"{bowl_balls//6}.{bowl_balls%6}"
            eco = bowl.get("runs",0) / (bowl_balls/6) if bowl_balls else 0.0
            d.rounded_rectangle((110, y, 1490, y+70), radius=13, fill=(37, 37, 43))
            _draw_scorecard_text(d, (135, y+10), player.full_name[:25], f_name, white)
            d.text((660, y+12), f"{bat.get('runs',0)} ({bat.get('balls',0)})", font=f_score, fill=white)
            d.text((900, y+15), f"SR {sr:.1f}  •  4s {bat.get('fours',0)}  •  6s {bat.get('sixes',0)}", font=f_small, fill=pale)
            d.text((1250, y+10), f"{bowl.get('wickets',0)}W/{bowl.get('runs',0)}R", font=f_name, fill=white)
            d.text((1250, y+40), f"{bowl_overs}ov  Eco {eco:.1f}", font=f_small, fill=pale)
            y += 78
        y += 15
    d.line((115, H-105, 1485, H-105), fill=red, width=2)
    d.text((120, H-88), "TEAM MODE  •  FINAL SCORECARD", font=f_small, fill=pale)
    out = io.BytesIO()
    img.save(out, format="PNG", optimize=True)
    out.seek(0)
    out.name = "spidey_team_scorecard.png"
    return out

async def team_finish_match(tm,context):
    if tm.phase == "finished":
        return
    tm.phase="finished"
    tm.innings_balls[tm.batting_team] = tm.legal_balls
    if tm.live_message_id:
        try:
            await context.bot.unpin_chat_message(tm.chat_id, tm.live_message_id)
        except Exception:
            log.info("Team Mode live score was not pinned or could not be unpinned")
    for uid, pending in list(PENDING_TEAM_DM.items()):
        if pending[0] == tm.chat_id and pending[1] == tm.code:
            PENDING_TEAM_DM.pop(uid, None)
    for job in context.job_queue.jobs():
        if job.name and job.name.startswith(f"team-{tm.chat_id}-"):
            job.schedule_removal()

    a,b=tm.total["a"],tm.total["b"]
    names = getattr(tm, "team_names", {"a":"TEAM A", "b":"TEAM B"})
    if tm.match_mode == "test" and len(tm.innings_scores) >= 4:
        first_side = tm.innings_scores[0]["side"]
        other_side = "b" if first_side == "a" else "a"
        first_total = sum(x["runs"] for x in tm.innings_scores if x["side"] == first_side)
        other_total = sum(x["runs"] for x in tm.innings_scores if x["side"] == other_side)
        fourth = tm.innings_scores[3]
        if fourth["runs"] >= tm.target:
            winner_side = fourth["side"]
            wickets_left = max(0, len(tm.teams[winner_side])-1-fourth["wickets"])
            result_line = f"🏆 {esc(names[winner_side])} ({winner_side.upper()}) won by {wickets_left} wickets!"
        elif first_total > other_total:
            winner_side = first_side
            margin = first_total - other_total - fourth["runs"]
            result_line = f"🏆 {esc(names[winner_side])} ({winner_side.upper()}) won by {max(0, margin)} runs!"
        elif other_total + fourth["runs"] > first_total:
            winner_side = other_side
            margin = other_total + fourth["runs"] - first_total
            result_line = f"🏆 {esc(names[winner_side])} ({winner_side.upper()}) won by {margin} runs!"
        else:
            winner_side = None
            result_line = "🤝 Test match drawn!"
    if tm.match_mode == "test" and len(tm.innings_scores) < 4:
        winner_side = None
        result_line = "⚠️ Test match ended before all four innings were completed."
    if tm.match_mode != "test":
        if tm.innings == 2:
            chasing = tm.batting_team
            first = "b" if chasing == "a" else "a"
        else:
            first, chasing = tm.batting_team, ("b" if tm.batting_team == "a" else "a")
        if a == b:
            result_line = "🤝 Match tied!"
            winner_side = None
        elif tm.total[first] > tm.total[chasing]:
            winner_side = first
            margin = tm.total[first] - tm.total[chasing]
            result_line = f"🏆 {esc(names[winner_side])} ({winner_side.upper()}) won by {margin} runs!"
        else:
            winner_side = chasing
            wickets_left = max(0, len(tm.teams[chasing]) - 1 - tm.wickets[chasing])
            result_line = f"🏆 {esc(names[winner_side])} ({winner_side.upper()}) won by {wickets_left} wickets!"

    try:
        scorecard = make_team_scorecard(tm, result_line, winner_side)
        caption = "🏆 <b>MATCH SUMMARY</b>\n" + result_line
        await context.bot.send_photo(tm.chat_id, photo=scorecard, caption=caption, parse_mode="HTML")
    except Exception:
        log.exception("Could not generate/send Team Mode scorecard image")

    # Always send the classic detailed text scorecard as well. Previously this
    # was only sent when image generation failed, so successful image delivery
    # silently hid the familiar FULL SCORECARD message from the group.
    if tm.match_mode == "test" and tm.innings_scores:
        inning_lines = [f"{entry['innings']}{'st' if entry['innings']==1 else 'nd' if entry['innings']==2 else 'rd' if entry['innings']==3 else 'th'} Innings — {esc(names[entry['side']])}: <b>{entry['runs']}/{entry['wickets']}</b> ({entry['balls']//6}.{entry['balls']%6} Ov)" for entry in tm.innings_scores]
        player_lines = ["📈 <b>PLAYER CAREER FIGURES</b>"]
        for side in ("a", "b"):
            player_lines.append(f"<b>{esc(names[side])}</b>")
            for player in tm.teams[side].values():
                bat = tm.match_batter_stats.get(player.id, {"runs":0,"balls":0,"outs":0})
                player_lines.append(f"• {esc(player.full_name)} — {bat.get('runs',0)} runs ({bat.get('balls',0)} balls), {bat.get('outs',0)} dismissals")
        summary = ["🏆 <b>TEST MATCH SUMMARY</b>", result_line, "", "📊 <b>INNINGS SCORECARD</b>"] + inning_lines + [""] + player_lines
    else:
        summary = ["🏆 <b>MATCH SUMMARY</b>", result_line, "", "📊 <b>FULL SCORECARD</b>",
                   team_final_scorecard_text(tm,"a"), "", team_final_scorecard_text(tm,"b")]
    await context.bot.send_message(tm.chat_id, "\n\n".join(summary), parse_mode="HTML")

    # Separate post-scorecard message: match highlights and achievements.
    all_players = [(side, player) for side in ("a", "b") for player in tm.teams[side].values()]
    def bat_stats(player): return tm.match_batter_stats.get(player.id, {"runs":0,"balls":0})
    def bowl_stats(player): return tm.match_bowler_stats.get(player.id, {"wickets":0,"runs":0,"balls":0})
    lines = ["🌟 <b>MATCH HIGHLIGHTS</b>", ""]
    top_batters = {}
    top_bowlers = {}
    for side in ("a", "b"):
        members = list(tm.teams[side].values())
        if not members: continue
        batter = max(members, key=lambda x: (bat_stats(x).get("runs",0), bat_stats(x).get("balls",0)))
        bowler = max(members, key=lambda x: (bowl_stats(x).get("wickets",0), -bowl_stats(x).get("runs",0)))
        top_batters[side] = batter; top_bowlers[side] = bowler
        lines.append(f"<b>{esc(names.get(side, 'TEAM '+side.upper()))}:</b>")
        bs = bat_stats(batter); ws = bowl_stats(bowler)
        lines.append(f"🏏 {mention(batter.id,batter.full_name)} - {bs.get('runs',0)} ({bs.get('balls',0)})")
        lines.append(f"🎾 {mention(bowler.id,bowler.full_name)} - {ws.get('wickets',0)}W - {ws.get('runs',0)}R ({ws.get('balls',0)//6}.{ws.get('balls',0)%6} Ov)")
        lines.append("")
    if all_players:
        def performance(player):
            bat=bat_stats(player); bowl=bowl_stats(player)
            return (bat.get("runs",0)+bowl.get("wickets",0)*20, bat.get("runs",0), bowl.get("wickets",0))
        pom=max((player for _,player in all_players), key=performance)
        pom_bat=bat_stats(pom); pom_bowl=bowl_stats(pom)
        achievements=["🏅 <b>SPECIAL ACHIEVEMENTS</b>",
            f"⚡ Player of the Match: {mention(pom.id,pom.full_name)}"]
        for _,player in all_players:
            wickets=bowl_stats(player).get("wickets",0)
            runs=bat_stats(player).get("runs",0)
            if wickets>=3:
                achievements.append(f"🎯 3+ Wicket Haul: {mention(player.id,player.full_name)} [{wickets}W]")
            if runs>=100: achievements.append(f"💯 Century: {mention(player.id,player.full_name)} [{runs}]")
            elif runs>=50: achievements.append(f"🔥 Fifty: {mention(player.id,player.full_name)} [{runs}]")
        lines.extend(achievements)
    if winner_side:
        lines.extend(["", f"👑 <b>WINNER: {esc(names.get(winner_side, 'TEAM '+winner_side.upper()))}</b>"])
    else:
        lines.extend(["", "🤝 <b>RESULT: MATCH TIED</b>"])
    await context.bot.send_message(tm.chat_id, "\n".join(lines), parse_mode="HTML")

    if tm.pom_sent or not all_players:
        return
    tm.pom_sent = True
    pom = max((player for _,player in all_players), key=lambda player: (
        bat_stats(player).get("runs",0)+bowl_stats(player).get("wickets",0)*20,
        bat_stats(player).get("runs",0), bowl_stats(player).get("wickets",0)))
    try:
        _team_stats_payload(tm, winner_side, pom)
        conn = _stats_db()
        try:
            fixture = conn.execute("SELECT tournament_id FROM tournament_fixtures WHERE venue_chat_id=? AND status='completed' ORDER BY fixture_id DESC LIMIT 1", (tm.chat_id,)).fetchone()
            if fixture:
                tid = fixture["tournament_id"]
                remaining = conn.execute("SELECT COUNT(*) FROM tournament_fixtures WHERE tournament_id=? AND status!='completed'", (tid,)).fetchone()[0]
                tour = conn.execute("SELECT awards_scheduled FROM tournaments WHERE tournament_id=?", (tid,)).fetchone()
                if remaining == 0 and tour and not tour[0]:
                    conn.execute("UPDATE tournaments SET awards_scheduled=1 WHERE tournament_id=?", (tid,)); conn.commit()
                    context.job_queue.run_once(tournament_final_awards_job, 5, data={"tournament_id": tid}, name=f"tour-awards-{tid}")
        finally:
            conn.close()
    except Exception:
        log.exception("Team career stats or tournament completion could not be recorded")
    bat = bat_stats(pom); bowl = bowl_stats(pom)
    caption = ("🏆 <b>PLAYER OF THE MATCH</b> 🏆\n\n"
        f"🌟 — {mention(pom.id,pom.full_name)} stole the show!\n"
        f"🏏 RUNS: {bat.get('runs',0)}\n🥎 WICKETS: {bowl.get('wickets',0)}\n\n"
        "🔥 An outstanding performance that made the difference!")
    profile_bytes = None
    try:
        photos = await context.bot.get_user_profile_photos(pom.id, limit=1)
        if photos and photos.total_count:
            photo_file = await context.bot.get_file(photos.photos[0][-1].file_id)
            profile_bytes = bytes(await photo_file.download_as_bytearray())
    except Exception:
        log.exception("Could not fetch Team POTM PFP; using default image")
    if profile_bytes:
        try:
            await context.bot.send_photo(tm.chat_id, photo=io.BytesIO(profile_bytes), caption=caption, parse_mode="HTML")
            return
        except Exception: log.exception("Could not send Team POTM PFP")
    fallback = MEDIA.get("potm_default")
    if isinstance(fallback,list): fallback=fallback[-1] if fallback else None
    if isinstance(fallback,dict): fallback=fallback.get("file_id")
    if fallback:
        try:
            await context.bot.send_photo(tm.chat_id, photo=fallback, caption=caption, parse_mode="HTML")
            return
        except Exception: log.exception("Could not send default Team POTM image")
    await context.bot.send_message(tm.chat_id, caption, parse_mode="HTML")

async def team_score_command(update,context):
    tm=TEAM_MATCHES.get(update.effective_chat.id)
    if not tm:
        await context.bot.send_message(update.effective_chat.id, "No Team Match found.");return
    await context.bot.send_message(update.effective_chat.id, await team_score_caption(tm),parse_mode="HTML")

async def team_changeovers(update,context):
    tm=TEAM_MATCHES.get(update.effective_chat.id)
    if not tm or update.effective_user.id!=tm.host_id:
        await context.bot.send_message(update.effective_chat.id, "Only the Team Match Host can change overs.");return
    if tm.phase != "overs":
        await context.bot.send_message(update.effective_chat.id, "⚠️ Overs can only be changed during the overs-selection stage.");return
    if not context.args:
        await context.bot.send_message(update.effective_chat.id, "Usage: /changeovers N (1–100)");return
    try:n=int(context.args[0])
    except ValueError:
        await context.bot.send_message(update.effective_chat.id, "Choose overs between 1 and 100.");return
    if not 1<=n<=100:
        await context.bot.send_message(update.effective_chat.id, "Choose overs between 1 and 100.");return
    tm.overs=n
    kb=InlineKeyboardMarkup([[InlineKeyboardButton(f"✅ CONFIRM {n} OVERS",callback_data=f"teamovers:{n}:{tm.code}")]])
    await context.bot.send_message(update.effective_chat.id, f"🎯 <b>CURRENT OVERS: {n}</b>\n\n👑 {mention(tm.host_id,tm.host_name)}, confirm to proceed to Captain Selection.",parse_mode="HTML",reply_markup=kb)


async def team_change_role(update,context,role):
    tm=TEAM_MATCHES.get(update.effective_chat.id)
    if not tm:
        await context.bot.send_message(update.effective_chat.id, "No Team Match found.");return
    uid=update.effective_user.id
    actor_side,_=team_member(tm,uid)
    args=list(context.args)
    side_arg=None
    if role=="changecap":
        side_token=next((a.lower() for a in args if a.lower() in ("a","b")),None)
        if side_token:
            side_arg=side_token
            args=[a for a in args if a.lower() not in ("a","b")]
    target=update.message.reply_to_message.from_user if update.message.reply_to_message else None
    username_arg=next((a for a in args if a.startswith("@")), None)
    if target is None and username_arg:
        name=username_arg.lstrip("@").lower()
        target=next((u for team in tm.teams.values() for u in team.values() if (u.username or "").lower()==name),None)
    if role=="changecap" and uid!=tm.host_id:
        await context.bot.send_message(update.effective_chat.id, "Only the Host can change a captain."); return
    if not target:
        await context.bot.send_message(update.effective_chat.id, f"Usage: reply to a teammate with /{role} or use /{role} @username")
        return
    target_side,target_player=team_member(tm,target.id)
    if not target_side:
        await context.bot.send_message(update.effective_chat.id, "Target must already be in this Team Match.")
        return

    if role=="changehost":
        if uid != tm.host_id and (not OWNER_ID or uid != OWNER_ID):
            await context.bot.send_message(update.effective_chat.id, "Only the current host can transfer host role.");return
        tm.host_id=target.id
        tm.host_name=target.full_name
    else:
        # Host/owner may manage either side; captains and vice-captains stay on their side.
        if role=="changecap":
            side=side_arg or target_side
            if side != target_side:
                await context.bot.send_message(update.effective_chat.id, "Target must belong to the selected team."); return
            tm.captains[side]=target.id
            if hasattr(tm, "team_names"):
                tm.team_names[side] = f"TEAM {target.full_name.upper()}"
            msg_id=getattr(tm,"captain_announcement_ids",{}).get(side)
            if msg_id:
                try: await context.bot.edit_message_text(f"👑 <b>{'🅰️ Team A' if side=='a' else '🅱️ Team B'} Captain:</b> — {mention(target.id,target.full_name)}", tm.chat_id, msg_id, parse_mode="HTML")
                except Exception: pass
        elif role=="changevc":
            if uid not in (tm.host_id,OWNER_ID) and actor_side != target_side:
                await context.bot.send_message(update.effective_chat.id, "Target must be in your own team."); return
            side=target_side
            if uid not in (tm.captains.get(side),tm.vice_caps.get(side),tm.host_id,OWNER_ID):
                await context.bot.send_message(update.effective_chat.id, "Only captain, vice-captain or host can transfer vice-captaincy.");return
            tm.vice_caps[side]=target.id
    await context.bot.send_message(update.effective_chat.id, f"✅ {role} transferred to {esc(target.full_name)}.",parse_mode="HTML")

async def changecap(update,context):await team_change_role(update,context,"changecap")
async def changevc(update,context):await team_change_role(update,context,"changevc")
async def changehost(update,context):await team_change_role(update,context,"changehost")

async def team_add_remove(update,context,add=True):
    tm=TEAM_MATCHES.get(update.effective_chat.id)
    if not tm or update.effective_user.id not in (tm.host_id,OWNER_ID):
        await context.bot.send_message(update.effective_chat.id, "Only the Team Match host can manage players.");return
    side_arg=context.args[0].lower() if context.args else ""
    if add and side_arg not in ("a","b"):
        await context.bot.send_message(update.effective_chat.id, "Usage: reply to a user with /add a or /add b");return
    target=update.message.reply_to_message.from_user if update.message.reply_to_message else None
    if not target and len(context.args)>1:
        username=context.args[1].lstrip("@").lower()
        target=next((u for team in tm.teams.values() for u in team.values() if (u.username or "").lower()==username),None)
    if not target:
        await context.bot.send_message(update.effective_chat.id, "Reply to a user (or use an existing @username).");return
    oldside,_=team_member(tm,target.id)
    if add:
        if oldside:await context.bot.send_message(update.effective_chat.id, "Player is already in a team.");return
        tm.teams[side_arg][target.id]=target
        added_as_non_striker = False
        if tm.phase == "live" and side_arg == tm.batting_team and tm.striker is not None and tm.non_striker == tm.striker and target.id != tm.striker:
            tm.non_striker = target.id
            tm.batter_stats.setdefault(target.id, {"runs":0,"balls":0,"out":False,"recent":[],"fours":0,"sixes":0})
            added_as_non_striker = True
        notice = f"{esc(target.full_name)} Added In Team {side_arg.upper()}"
        if added_as_non_striker:
            notice += f"\n🎯 {mention(target.id, target.full_name)} automatically takes the non-striker's end!"
        await context.bot.send_message(update.effective_chat.id, notice, parse_mode="HTML")
    else:
        if not oldside:await context.bot.send_message(update.effective_chat.id, "Player is not in this match.");return
        if target.id in (tm.striker,tm.non_striker,tm.bowler):
            await context.bot.send_message(update.effective_chat.id, "Select a replacement for the active role before removing this player.");return
        if target.id in (tm.host_id, tm.captains.get(oldside), tm.vice_caps.get(oldside)):
            await context.bot.send_message(update.effective_chat.id, "Transfer the host/captain role before removing this player.");return
        del tm.teams[oldside][target.id]
        await context.bot.send_message(update.effective_chat.id, f"{esc(target.full_name)} removed from Team {oldside.upper()}.",parse_mode="HTML")

async def team_add(update,context):await team_add_remove(update,context,True)
async def team_remove(update,context):await team_add_remove(update,context,False)

async def setmedia(update, context):
    if not OWNER_ID or update.effective_user.id != OWNER_ID:
        await context.bot.send_message(update.effective_chat.id, "<b>Only the bot owner can set global media.</b>", parse_mode="HTML"); return
    if not context.args:
        await context.bot.send_message(update.effective_chat.id, "Usage: reply to media with /setmedia KEY", parse_mode="HTML"); return
    raw_key=context.args[0].replace("-","_")
    aliases={k.lower():k for k in MEDIA_KEYS}
    key=aliases.get(raw_key.lower(), raw_key)
    if key not in MEDIA_KEYS and key not in {"1","2","3","4","5","6"}:
        await context.bot.send_message(update.effective_chat.id, "Unknown media key."); return
    msg=update.message.reply_to_message
    if not msg:
        await context.bot.send_message(update.effective_chat.id, "Reply to a photo, video or GIF with /setmedia KEY."); return
    if msg.photo: item={"kind":"photo","file_id":msg.photo[-1].file_id}
    elif msg.video: item={"kind":"video","file_id":msg.video.file_id}
    elif msg.animation: item={"kind":"animation","file_id":msg.animation.file_id}
    else: await context.bot.send_message(update.effective_chat.id, "Supported: photo, video, GIF."); return
    existing=MEDIA.get(key,[])
    if not isinstance(existing,list): existing=[existing] if existing else []
    existing.append(item); MEDIA[key]=existing; save_media()
    await context.bot.send_message(update.effective_chat.id, f"✅ Saved media #{len(existing)} for {esc(key)}.",parse_mode="HTML")

async def settestmedia(update, context):
    if not OWNER_ID or update.effective_user.id != OWNER_ID:
        await update.message.reply_text("Only the bot owner can set Test Mode media."); return
    if not context.args:
        await update.message.reply_text("Usage: reply to media with /settestmedia striker|nonstriker|newbatter|0-6"); return
    raw = context.args[0].lower().replace("-", "_")
    raw = {"non_striker":"nonstriker", "new_batter":"newbatter"}.get(raw, raw)
    if raw not in {"striker","nonstriker","newbatter","0","1","2","3","4","5","6"}:
        await update.message.reply_text("Valid keys: striker, nonstriker, newbatter, 0, 1, 2, 3, 4, 5, 6"); return
    msg = update.message.reply_to_message
    if not msg:
        await update.message.reply_text("Reply to a photo, video or GIF with /settestmedia KEY."); return
    if msg.photo: item={"kind":"photo","file_id":msg.photo[-1].file_id}
    elif msg.video: item={"kind":"video","file_id":msg.video.file_id}
    elif msg.animation: item={"kind":"animation","file_id":msg.animation.file_id}
    else: await update.message.reply_text("Supported: photo, video, GIF."); return
    key = f"test_{raw}"
    existing = MEDIA.get(key, [])
    if not isinstance(existing, list): existing = [existing] if existing else []
    existing.append(item); MEDIA[key] = existing; save_media()
    await update.message.reply_text(f"✅ Saved Test Mode media #{len(existing)} for {key}.")

async def setpotmdefault(update, context):
    if not OWNER_ID or update.effective_user.id != OWNER_ID:
        await update.message.reply_text("🛡️ Only the bot owner can set the default POTM image.")
        return
    msg = update.message.reply_to_message
    if not msg or not msg.photo:
        await update.message.reply_text("📸 Reply to a photo with /setpotmdefault.")
        return
    MEDIA["potm_default"] = {"kind":"photo", "file_id":msg.photo[-1].file_id}
    save_media()
    await update.message.reply_text("✅ Default POTM image saved! It will be used when a player's Telegram PFP is unavailable.")

async def delpotmdefault(update, context):
    if not OWNER_ID or update.effective_user.id != OWNER_ID:
        await update.message.reply_text("🛡️ Only the bot owner can delete the default POTM image.")
        return
    MEDIA.pop("potm_default", None)
    save_media()
    await update.message.reply_text("🗑️ Default POTM image removed.")


async def deletemedia(update, context):
    if not OWNER_ID or update.effective_user.id != OWNER_ID:
        await context.bot.send_message(update.effective_chat.id, "Only the bot owner can delete media."); return
    if not context.args:
        await context.bot.send_message(update.effective_chat.id, "Usage: /deletemedia KEY [NUMBER]"); return
    raw_key=context.args[0].replace("-","_"); key={k.lower():k for k in MEDIA_KEYS}.get(raw_key.lower(),raw_key); value=MEDIA.get(key)
    if value is None: await context.bot.send_message(update.effective_chat.id, "No media saved for this key."); return
    if len(context.args)>1:
        try: idx=int(context.args[1])-1
        except ValueError: await context.bot.send_message(update.effective_chat.id, "Use a valid media number."); return
        items=value if isinstance(value,list) else [value]
        if idx<0 or idx>=len(items): await context.bot.send_message(update.effective_chat.id, "Media number not found."); return
        items.pop(idx); MEDIA[key]=items if items else None
        if not items: MEDIA.pop(key,None)
    else: MEDIA.pop(key,None)
    save_media(); await context.bot.send_message(update.effective_chat.id, "✅ Media deleted.")

async def medialists(update, context):
    rows=[]
    visible_keys=set(MEDIA_KEYS) | {"1","2","3","4","5","6"}
    for k,v in sorted(MEDIA.items()):
        if k not in visible_keys: continue
        rows.append(f"• <code>{esc(k)}</code> — {len(v) if isinstance(v,list) else 1}")
    await context.bot.send_message(update.effective_chat.id, "<b>SAVED MEDIA</b>\n\n"+("\n".join(rows) if rows else "No media saved."),parse_mode="HTML")

async def checkmedia(update, context):
    if not context.args: await context.bot.send_message(update.effective_chat.id, "Usage: /checkmedia KEY"); return
    raw_key=context.args[0].replace("-","_"); key={k.lower():k for k in MEDIA_KEYS}.get(raw_key.lower(),raw_key); value=MEDIA.get(key)
    items=value if isinstance(value,list) else ([value] if value else [])
    if not items: await context.bot.send_message(update.effective_chat.id, "No media saved for this key."); return
    for i,item in enumerate(items,1):
        if isinstance(item, dict):
            kind=item.get("kind","photo"); fid=item.get("file_id")
        else:
            kind="photo"; fid=item
        try:
            if kind=="video": await context.bot.send_video(update.effective_chat.id,fid,caption=f"{key} · {i}")
            elif kind=="animation": await context.bot.send_animation(update.effective_chat.id,fid,caption=f"{key} · {i}")
            else: await context.bot.send_photo(update.effective_chat.id,fid,caption=f"{key} · {i}")
        except Exception: pass

async def media(update, context):
    rows = []
    for key in MEDIA_KEYS + ["1","2","3","4","5","6"]:
        rows.append(f"• <code>{key}</code> — {len(MEDIA[key]) if isinstance(MEDIA.get(key), list) else ('✅ SET' if key in MEDIA else 'Not set')}")
    await context.bot.send_message(update.effective_chat.id, "<b>GLOBAL MEDIA KEYS</b>\n\n" + "\n".join(rows), parse_mode="HTML")

async def start(update, context):
    if update.effective_chat and update.effective_chat.type == ChatType.PRIVATE:
        _register_recipient(update.effective_chat.id, "user")
    caption = (
        "🏏 <b>WELCOME TO SPIDEY CRICKET BOT!</b> 🕷️\n\n"
        "⚡ Add me to your group and use /startcricket to play!\n\n"
        "📩 Players must press <b>START</b> here before their bowling turn.\n\n"
        "🔥 LET'S PLAY!"
    )
    await send_media(context.bot, update.effective_chat.id, "start", caption)

# Persistent recipient registry and owner broadcast wizard.
REGISTRY_DB = os.getenv("REGISTRY_DB", "spidey_registry.sqlite3")
BROADCAST_LOCK = asyncio.Lock()
BROADCAST_CANCEL = asyncio.Event()
BROADCAST_TASK = None

def _registry_conn():
    c=sqlite3.connect(REGISTRY_DB)
    c.execute("CREATE TABLE IF NOT EXISTS recipients (chat_id INTEGER PRIMARY KEY, kind TEXT NOT NULL, active INTEGER NOT NULL DEFAULT 1)")
    return c

def _register_recipient(chat_id, kind):
    try:
        c=_registry_conn(); c.execute("INSERT INTO recipients(chat_id,kind,active) VALUES(?,?,1) ON CONFLICT(chat_id) DO UPDATE SET kind=excluded.kind,active=1",(int(chat_id),kind)); c.commit(); c.close()
    except Exception: log.exception("Recipient registry update failed")

def _recipient_ids():
    c=_registry_conn(); rows=c.execute("SELECT chat_id FROM recipients WHERE active=1 ORDER BY kind,chat_id").fetchall(); c.close()
    return [r[0] for r in rows]

async def registry_tracker(update, context):
    chat=update.effective_chat
    if not chat: return
    if chat.type==ChatType.PRIVATE:
        _register_recipient(chat.id,"user")
    elif chat.type in (ChatType.GROUP,ChatType.SUPERGROUP):
        _register_recipient(chat.id,"group")

async def broadcast_send(bot, recipients, source_chat_id=None, source_message_id=None, text=None, button=None, separate_text=False):
    sent=failed=blocked=0; remaining=len(recipients)
    for index,cid in enumerate(recipients):
        if BROADCAST_CANCEL.is_set(): break
        try:
            if source_message_id:
                await bot.copy_message(chat_id=cid,from_chat_id=source_chat_id,message_id=source_message_id,
                    caption=None if separate_text else (html.escape(text) if text else None),parse_mode=None if separate_text or not text else "HTML",reply_markup=button)
                if separate_text and text:
                    await bot.send_message(chat_id=cid,text=html.escape(text),parse_mode="HTML",reply_markup=button,disable_web_page_preview=True)
            else:
                await bot.send_message(chat_id=cid,text=html.escape(text or ""),parse_mode="HTML",reply_markup=button,disable_web_page_preview=True)
            sent+=1
        except Exception as e:
            failed+=1
            if "blocked" in str(e).lower() or "deactivated" in str(e).lower():
                blocked+=1
                try:
                    c=_registry_conn(); c.execute("UPDATE recipients SET active=0 WHERE chat_id=?",(cid,)); c.commit(); c.close()
                except Exception: pass
        remaining=len(recipients)-index-1
        await asyncio.sleep(0.04)
    return sent,failed,blocked,remaining

async def _start_broadcast_job(update, context, payload):
    global BROADCAST_TASK
    if BROADCAST_TASK is not None and not BROADCAST_TASK.done():
        await update.effective_message.reply_text("⚠️ A broadcast is already running. Use /cbroadcast to cancel it."); return
    BROADCAST_CANCEL.clear()
    async def runner():
        async with BROADCAST_LOCK:
            recipients=_recipient_ids()
            result=await broadcast_send(context.bot,recipients,**payload)
            sent,failed,blocked,remaining=result
            status="🛑 <b>Broadcast cancelled.</b>" if BROADCAST_CANCEL.is_set() else "✅ <b>Broadcast completed.</b>"
            report = (f"{status}\n\n📨 Sent: <b>{sent}</b>\n⚠️ Failed: <b>{failed}</b>\n🚫 Blocked: <b>{blocked}</b>\n⏳ Remaining: <b>{remaining}</b>")
            await context.bot.send_message(OWNER_ID, report, parse_mode="HTML")
    BROADCAST_TASK=asyncio.create_task(runner())
    await update.effective_message.reply_text(f"📢 Broadcast started for <b>{len(_recipient_ids())}</b> registered chats.",parse_mode="HTML")

async def broadcast_cmd(update, context):
    if update.effective_user.id!=OWNER_ID:
        await update.effective_message.reply_text("⛔ Owner only."); return
    msg=update.effective_message
    if msg.reply_to_message:
        original=msg.reply_to_message
        caption=" ".join(context.args).strip() or (original.caption or original.text or "")
        if original.text:
            await _start_broadcast_job(update,context,{"text":caption})
        else:
            sticker=bool(original.sticker)
            await _start_broadcast_job(update,context,{"source_chat_id":msg.chat_id,"source_message_id":original.message_id,"text":caption,"separate_text":sticker})
        return
    if context.args:
        await _start_broadcast_job(update,context,{"text":" ".join(context.args)})
        return
    if msg.chat.type!=ChatType.PRIVATE:
        await msg.reply_text("DM me and use /broadcast to open the broadcast wizard."); return
    context.user_data["broadcast_wizard"]={"step":"content"}
    await msg.reply_text("📢 <b>Broadcast Wizard</b>\n\nSend a text, photo, video, GIF or sticker for the broadcast.",parse_mode="HTML")

async def broadcast_wizard_message(update, context):
    state=context.user_data.get("broadcast_wizard")
    if not state or update.effective_user.id!=OWNER_ID or update.effective_chat.type!=ChatType.PRIVATE: return
    msg=update.effective_message
    if state.get("step")=="content":
        state["chat_id"]=msg.chat_id; state["message_id"]=msg.message_id
        state["text"]=msg.text if msg.text and not msg.text.startswith("/") else (msg.caption or "")
        state["has_media"]=bool(msg.photo or msg.video or msg.animation or msg.document or msg.sticker)
        state["separate_text"]=bool(msg.sticker)
        state["step"]="button_choice"
        kb=InlineKeyboardMarkup([[InlineKeyboardButton("✅ Add Inline Button",callback_data="bcast:yes"),InlineKeyboardButton("❌ No Button",callback_data="bcast:no")]])
        await msg.reply_text("🔘 Do you want to attach an inline button?",reply_markup=kb); raise ApplicationHandlerStop
    if state.get("step")=="button_text":
        state["button_text"]=(msg.text or "").strip()
        if not state["button_text"]: await msg.reply_text("Send a valid button label."); raise ApplicationHandlerStop
        state["step"]="button_url"; await msg.reply_text("Now send the button URL (https://...)"); raise ApplicationHandlerStop
    if state.get("step")=="button_url":
        url=(msg.text or "").strip()
        if not url.startswith(("https://","http://")): await msg.reply_text("⚠️ URL must start with http:// or https://"); raise ApplicationHandlerStop
        state["url"]=url; state["step"]="confirm"
        await _broadcast_preview(msg, state); raise ApplicationHandlerStop

async def _broadcast_preview(msg,state):
    summary=("📢 <b>BROADCAST PREVIEW</b>\n\n"
        f"📦 Content: {'Media' if state.get('has_media') else 'Text'}\n"
        f"📝 Caption/Text: {html.escape((state.get('text') or '[No caption]').strip())[:700]}\n"
        f"🔘 Button: {html.escape(state.get('button_text','None'))}\n"
        f"👥 Recipients: {len(_recipient_ids())}\n\nConfirm to start sending.")
    kb=InlineKeyboardMarkup([[InlineKeyboardButton("✅ CONFIRM & BROADCAST",callback_data="bcast:confirm"),InlineKeyboardButton("❌ CANCEL",callback_data="bcast:cancel")]])
    await msg.reply_text(summary,parse_mode="HTML",reply_markup=kb)

async def broadcast_callback(update,context):
    q=update.callback_query
    if q.from_user.id!=OWNER_ID: await q.answer("Owner only.",show_alert=True); return
    state=context.user_data.get("broadcast_wizard",{})
    action=q.data.split(":",1)[1]
    if action in ("yes","no"):
        if not state: await q.answer("Wizard expired.",show_alert=True); return
        await q.answer()
        if action=="yes": state["step"]="button_text"; await q.edit_message_text("✏️ Send the inline button text in this DM.")
        else: state["step"]="confirm"; await _broadcast_preview(q.message,state)
        return
    if action=="cancel": context.user_data.pop("broadcast_wizard",None); await q.answer("Cancelled."); await q.edit_message_text("❌ Broadcast cancelled."); return
    if action=="confirm":
        if not state or state.get("step")!="confirm": await q.answer("Preview expired.",show_alert=True); return
        button=None
        if state.get("url"):
            button=InlineKeyboardMarkup([[InlineKeyboardButton(state["button_text"],url=state["url"]) ]])
        payload={"source_chat_id":state["chat_id"],"source_message_id":state["message_id"],"text":state.get("text"),"button":button,"separate_text":state.get("separate_text",False)} if state.get("has_media") else {"text":state.get("text") or "", "button":button}
        context.user_data.pop("broadcast_wizard",None)
        await q.answer("Broadcast confirmed.")
        await q.edit_message_text("🚀 Broadcast confirmed. Starting...")
        class _M: pass
        fake=_M(); fake.effective_message=q.message
        await _start_broadcast_job(fake,context,payload)

async def cbroadcast_cmd(update,context):
    if update.effective_user.id!=OWNER_ID: await update.effective_message.reply_text("⛔ Owner only."); return
    if BROADCAST_TASK is None or BROADCAST_TASK.done(): await update.effective_message.reply_text("ℹ️ No broadcast is running."); return
    BROADCAST_CANCEL.set()
    await update.effective_message.reply_text("🛑 Cancellation requested. Sending will stop before the next recipient.")


HELP_CATEGORIES = {
    "match": ("🏏 MATCH COMMANDS", [
        ("/startcricket", "Open the match setup menu in a group."),
        ("/1v1 [@username]", "Reply to a player or use @username to challenge them."),
        ("/endmatch", "End the active match (host/group admin)."),
        ("/ping", "Check latency, network speed, uptime and server resources."),
        ("/setupauction", "Owner/Sudo: create a group-bound auction with AUTO or MANUAL player entry."),
        ("/register", "Register yourself in a MANUAL auction player pool."),
        ("/setbase 2", "Set the common player base price in lakh units."),
        ("/bid 2", "Place a bid in lakh units using your assigned captain/VC team."),
        ("/endauction", "Auction creator or bot Owner: confirm and end this group's auction."),
        ("/broadcast", "Owner: send a message or media to registered users and groups."),
        ("/cbroadcast", "Owner: cancel a running broadcast."),
        ("/makdaforce [reply/@username/USER_ID]", "Owner: grant persistent Sudo access."),
        ("/rmsudo USER_ID", "Owner: revoke Sudo access (owner protected)."),
        ("/sudolist", "Owner: list all registered Sudo users."),
    ]),
    "player": ("👤 PLAYER COMMANDS", [
        ("/joinsolo", "Join the Solo queue or request to enter mid-match."),
        ("/join", "Quickly join the Solo queue."),
        ("/leavesolo", "Leave the open Solo queue."),
        ("/addsolo", "Host adds a player by replying to their message."),
        ("/rejoin", "Request host approval after a bowler timeout."),
    ]),
    "solo": ("🎮 SOLO MODE", [
        ("/teams", "View the Solo match lineup."),
        ("/forcestart", "Host starts before the queue timer ends."),
        ("/scoreboard", "View the Solo player scores."),
    ]),
    "team": ("👥 TEAM MODE", [
        ("/joina / /joinb", "Join Team A or Team B."),
        ("/startmatch", "Host opens the overs selection."),
        ("/batting N", "Batting captain selects a batter by squad number."),
        ("/bowling N", "Bowling captain selects a bowler by squad number."),
        ("/score", "View the live Team score."),
        ("/changeovers N", "Host changes overs before confirmation."),
        ("/changecap A|B", "Host transfers captaincy (reply or @username)."),
        ("/changevc", "Transfer vice-captaincy."),
        ("/changehost", "Host transfers the host role (reply or @username)."),
        ("/add A|B / /remove", "Host adds or removes a team player."),
        ("/rebat", "Host brings an OUT batter back (reply to them or use @username)."),
        ("/shift", "Host moves a player to the opposite team (reply or @username)."),
    ]),
    "stats": ("📊 STATS & RECORDS", [
        ("/mystats", "View your permanent career stats."),
        ("/stats @username / USER_ID", "View another player's career stats (or reply to them)."),
        ("/scoreboard", "View the Solo scoreboard."),
        ("/score", "View the live Team score."),
        ("/teams", "View the Solo lineup."),
    ]),
    "admin": ("⚙️ ADMIN & MEDIA", [
        ("/setmedia KEY", "Owner: save global media by replying to a photo/video/GIF."),
        ("/settestmedia KEY", "Owner: save Test Mode striker, non-striker, new-batter and 0–6 shot media."),
        ("/setpotmdefault", "Owner: set the fallback POTM image (reply to a photo)."),
        ("/delpotmdefault", "Owner: remove the fallback POTM image."),
        ("/media", "Show global media key status."),
        ("/ping", "Check bot latency."),
    ]),
}


def help_home_keyboard():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("🏏 MATCH COMMANDS", callback_data="help:match"), InlineKeyboardButton("👤 PLAYER COMMANDS", callback_data="help:player")],
        [InlineKeyboardButton("🎮 SOLO MODE", callback_data="help:solo"), InlineKeyboardButton("👥 TEAM MODE", callback_data="help:team")],
        [InlineKeyboardButton("📊 STATS & RECORDS", callback_data="help:stats"), InlineKeyboardButton("⚙️ ADMIN & MEDIA", callback_data="help:admin")],
    ])


def help_category_text(key):
    title, commands = HELP_CATEGORIES[key]
    lines = [f"<b>{title}</b>", ""]
    for command, description in commands:
        lines.append(f"<code>{esc(command)}</code> — {esc(description)}")
    return "\n".join(lines)


async def help_cmd(update, context):
    caption = (
        "🕷️ <b>SPIDEY CRICKET — HELP CENTER</b>\n\n"
        "Choose a category below to view commands and how to use them."
    )
    await send_media(context.bot, update.effective_chat.id, "help", caption,
                     reply_markup=help_home_keyboard())


async def help_callback(update, context):
    q = update.callback_query
    key = q.data.split(":", 1)[1] if ":" in q.data else ""
    await q.answer()
    if key == "home":
        text = ("🕷️ <b>SPIDEY CRICKET — HELP CENTER</b>\n\n"
                "Choose a category below to view commands and how to use them.")
        markup = help_home_keyboard()
    elif key in HELP_CATEGORIES:
        text = help_category_text(key)
        markup = InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ BACK TO HELP", callback_data="help:home")]])
    else:
        return
    try:
        if q.message.photo or q.message.video or q.message.animation:
            await q.edit_message_caption(caption=text, parse_mode="HTML", reply_markup=markup)
        else:
            await q.edit_message_text(text, parse_mode="HTML", reply_markup=markup)
    except Exception:
        log.exception("Could not update Help menu")


def _read_cpu_ram():
    cpu = "N/A"; ram = "N/A"
    try:
        with open("/proc/stat", "r", encoding="utf-8") as f: a=list(map(int,f.readline().split()[1:]))
        time.sleep(0.12)
        with open("/proc/stat", "r", encoding="utf-8") as f: b=list(map(int,f.readline().split()[1:]))
        idle_a=a[3]+(a[4] if len(a)>4 else 0); idle_b=b[3]+(b[4] if len(b)>4 else 0)
        total_a=sum(a); total_b=sum(b); delta=max(1,total_b-total_a)
        cpu=f"{max(0,min(100,(1-(idle_b-idle_a)/delta)*100)):.1f}%"
    except Exception: pass
    try:
        values={}
        with open("/proc/meminfo","r",encoding="utf-8") as f:
            for line in f:
                k,v=line.split(":",1); values[k]=int(v.strip().split()[0])
        total=values.get("MemTotal",0); available=values.get("MemAvailable",0)
        if total: ram=f"{(total-available)/total*100:.1f}% ({(total-available)/1024:.0f}/{total/1024:.0f} MB)"
    except Exception: pass
    return cpu,ram

def _network_speed_test():
    # Cloudflare public speed-test endpoint; capped transfer sizes and timeout.
    down = up = None
    try:
        req=urllib.request.Request("https://speed.cloudflare.com/__down?bytes=5000000",headers={"User-Agent":"SpideyCricketBot/1.0"})
        t=time.perf_counter()
        with urllib.request.urlopen(req,timeout=8) as response: data=response.read(5_000_000)
        elapsed=max(0.001,time.perf_counter()-t); down=(len(data)*8/elapsed)/1_000_000
    except Exception: pass
    try:
        payload=b"0"*500_000
        req=urllib.request.Request("https://speed.cloudflare.com/__up",data=payload,headers={"Content-Type":"application/octet-stream","User-Agent":"SpideyCricketBot/1.0"},method="POST")
        t=time.perf_counter()
        with urllib.request.urlopen(req,timeout=8) as response: response.read(256)
        elapsed=max(0.001,time.perf_counter()-t); up=(len(payload)*8/elapsed)/1_000_000
    except Exception: pass
    return down,up


def _resolve_team_target(update, context, tm):
    """Resolve a player from a replied-to message or @username in this match."""
    reply = update.effective_message.reply_to_message
    if reply and reply.from_user:
        uid = reply.from_user.id
        side, player = team_member(tm, uid)
        return uid, side, player
    if not context.args:
        return None, None, None
    username = context.args[0].strip().lstrip("@").lower()
    for side in ("a", "b"):
        for uid, player in tm.teams[side].items():
            if (getattr(player, "username", None) or "").lower() == username:
                return uid, side, player
    return None, None, None


async def rebat_cmd(update, context):
    chat = update.effective_chat
    tm = TEAM_MATCHES.get(chat.id) if chat else None
    if not tm or tm.phase not in ("live", "lineup") or tm.match_mode not in ("normal", "test", "powerplay"):
        await update.effective_message.reply_text("⚠️ /rebat is available only in an active Team Mode or Test Mode match.")
        return
    if update.effective_user.id != tm.host_id:
        await update.effective_message.reply_text("⛔ Only the match host can use /rebat.")
        return
    uid, side, player = _resolve_team_target(update, context, tm)
    if not player:
        await update.effective_message.reply_text("⚠️ Reply to an OUT player's message or use /rebat @username. The player must be in this match.")
        return
    stats = tm.batter_stats.get(uid, {})
    if not stats.get("out"):
        await update.effective_message.reply_text("⚠️ This player is not currently OUT in the batting innings.")
        return
    if side != tm.batting_team:
        await update.effective_message.reply_text("⚠️ REBAT can only be given to an OUT player from the current batting team.")
        return
    caption = (
        "⚠️ <b>REBAT CONFIRMATION REQUIRED</b>\n\n"
        f"🏏 You are about to REBAT {mention(uid, player.full_name)} and bring them back into the match.\n\n"
        "❓ Are you sure you want to proceed with REBAT?\n"
        "Tap YES to confirm or NO to cancel this action."
    )
    keyboard = InlineKeyboardMarkup([[
        InlineKeyboardButton("✅ YES", callback_data=f"rebat:yes:{tm.chat_id}:{uid}:{tm.host_id}"),
        InlineKeyboardButton("❌ NO", callback_data=f"rebat:no:{tm.chat_id}:{uid}:{tm.host_id}"),
    ]])
    await update.effective_message.reply_text(caption, parse_mode="HTML", reply_markup=keyboard)


async def rebat_callback(update, context):
    q = update.callback_query
    try:
        _, action, chat_text, uid_text, host_text = q.data.split(":")
        chat_id, uid, host_id = int(chat_text), int(uid_text), int(host_text)
    except Exception:
        await q.answer("Invalid REBAT request.", show_alert=True)
        return
    tm = TEAM_MATCHES.get(chat_id)
    if not tm or tm.host_id != host_id or q.from_user.id != host_id:
        await q.answer("Only the match host can confirm this action.", show_alert=True)
        return
    if action == "no":
        await q.answer("REBAT cancelled.")
        await q.edit_message_text("❌ <b>REBAT CANCELLED</b>", parse_mode="HTML")
        return
    if action != "yes" or tm.phase not in ("live", "lineup") or tm.match_mode not in ("normal", "test", "powerplay"):
        await q.answer("This REBAT request is no longer valid.", show_alert=True)
        return
    side, player = team_member(tm, uid)
    stats = tm.batter_stats.get(uid)
    if not player or side != tm.batting_team or not stats or not stats.get("out"):
        await q.answer("This player is no longer eligible for REBAT.", show_alert=True)
        return
    stats["out"] = False
    if tm.match_mode == "test":
        stats["hearts"] = max(1, int(stats.get("hearts", 0)))
    tm.wickets[side] = max(0, tm.wickets.get(side, 0) - 1)
    aggregate = tm.match_batter_stats.get(uid)
    if aggregate:
        aggregate["outs"] = max(0, aggregate.get("outs", 0) - 1)
    await q.answer("REBAT enabled!")
    await q.edit_message_text(
        "✅ <b>REBAT SUCCESSFUL</b>\n\n"
        "🏏 <b>PLAYER BACK IN THE GAME!</b>\n\n"
        f"🌟 {mention(uid, player.full_name)} is now eligible to bat again for <b>{esc(tm.team_names.get(side, 'TEAM ' + side.upper()))} ({side.upper()})</b>.\n\n"
        "👑 The batting captain can bring the player to the crease using <code>/batting</code>.",
        parse_mode="HTML"
    )
    await team_publish_score(tm, context, force_image=True)


async def shift_cmd(update, context):
    chat = update.effective_chat
    tm = TEAM_MATCHES.get(chat.id) if chat else None
    if not tm or tm.phase not in ("joining", "lineup", "live") or tm.match_mode not in ("normal", "test", "powerplay"):
        await update.effective_message.reply_text("⚠️ /shift is available only in Team Mode and Test Mode matches.")
        return
    if update.effective_user.id != tm.host_id:
        await update.effective_message.reply_text("⛔ Only the match host can use /shift.")
        return
    uid, old_side, player = _resolve_team_target(update, context, tm)
    if not player:
        await update.effective_message.reply_text("⚠️ Reply to a player's message or use /shift @username. The player must be in this match.")
        return
    if uid in (tm.striker, tm.non_striker, tm.bowler):
        await update.effective_message.reply_text("⚠️ This player is currently active in the game. Shift them after their current role is finished.")
        return
    if tm.captains.get(old_side) == uid or tm.vice_caps.get(old_side) == uid:
        await update.effective_message.reply_text("⚠️ Transfer captaincy or vice-captaincy first, then use /shift.")
        return
    new_side = "b" if old_side == "a" else "a"
    tm.teams[old_side].pop(uid, None)
    tm.teams[new_side][uid] = player
    if tm.captains.get(old_side) == uid:
        tm.captains.pop(old_side, None)
        tm.captains[new_side] = uid
    if tm.vice_caps.get(old_side) == uid:
        tm.vice_caps.pop(old_side, None)
        tm.vice_caps[new_side] = uid
    tm.selected_openers = [x for x in tm.selected_openers if x != uid]
    # Give the transferred player a clean innings record for the new side.
    tm.batter_stats.pop(uid, None)
    tm.bowler_stats.pop(uid, None)
    tm.zero_streak.pop(uid, None)
    await update.effective_message.reply_text(
        "🔄 <b>PLAYER TRANSFERRED!</b>\n\n"
        "🏏 A team change has been made!\n\n"
        f"👤 {mention(uid, player.full_name)} has moved from <b>{esc(tm.team_names.get(old_side, 'TEAM ' + old_side.upper()))} ({old_side.upper()})</b> "
        f"to <b>{esc(tm.team_names.get(new_side, 'TEAM ' + new_side.upper()))} ({new_side.upper()})</b>.\n\n"
        "⚡ The player will now represent their new side for the remainder of the match!",
        parse_mode="HTML"
    )


async def ping(update, context):
    started=time.perf_counter()
    msg=await update.effective_message.reply_text("🏓 <b>Running Spidey system check...</b>",parse_mode="HTML")
    latency=(time.perf_counter()-started)*1000
    cpu,ram=_read_cpu_ram()
    down,up=await asyncio.to_thread(_network_speed_test)
    uptime="N/A"
    try:
        uptime=str(timedelta(seconds=int(time.monotonic()-BOT_START_TIME)))
    except Exception: pass
    network="🟢 Online" if down is not None or up is not None else "⚠️ Speed test unavailable"
    dtext=f"{down:.2f} Mbps" if down is not None else "N/A"
    utext=f"{up:.2f} Mbps" if up is not None else "N/A"
    text=(f"📡 <b>Ping:</b> {latency:.0f} ms\n"
          f"📥 <b>Download:</b> {dtext}\n"
          f"📤 <b>Upload:</b> {utext}\n"
          f"⏱️ <b>Uptime:</b> {uptime}\n"
          f"💻 <b>CPU:</b> {cpu}\n"
          f"🧠 <b>RAM:</b> {ram}\n"
          f"🌐 <b>Network:</b> {network}")
    await msg.edit_text(text,parse_mode="HTML")


async def can_end_match(update, match, context):
    uid = update.effective_user.id
    if uid == match.host_id or uid == OWNER_ID or uid in SUDOS:
        return True
    try:
        member = await context.bot.get_chat_member(match.chat_id, uid)
        return member.status in ("administrator", "creator")
    except Exception:
        return False

async def endmatch(update, context):
    chat_id=update.effective_chat.id
    tm=TEAM_MATCHES.get(chat_id); match=MATCHES.get(chat_id)
    active=tm if tm and tm.phase!="finished" else match
    if not active or active.phase=="finished":
        await update.message.reply_text("⚠️ No active match found."); return
    if active is tm:
        allowed=update.effective_user.id==tm.host_id
        if not allowed:
            try: allowed=(await context.bot.get_chat_member(chat_id,update.effective_user.id)).status in ("administrator","creator")
            except Exception: allowed=False
    else: allowed=await can_end_match(update,active,context)
    if not allowed:
        await update.message.reply_text("🛡️ Only the match host or a group admin can end this match."); return
    prefix="teamend" if active is tm else "endmatch"
    kb=InlineKeyboardMarkup([[InlineKeyboardButton("🏁 END MATCH",callback_data=f"{prefix}:ask:{chat_id}:{active.code}"),InlineKeyboardButton("↩️ KEEP PLAYING",callback_data=f"{prefix}:keep:{chat_id}:{active.code}")]])
    await context.bot.send_message(chat_id,"🏁 <b>END MATCH CONFIRMATION</b>\n\n⚠️ Are you sure you want to end this match?\n\n📊 The current match will be stopped and its final statistics will be recorded.\n\n👇 Confirm your decision below:",parse_mode="HTML",reply_markup=kb)

async def _endmatch_second_confirmation(q, context, active, prefix, chat_id):
    kb=InlineKeyboardMarkup([[InlineKeyboardButton("✅ YES, I'M SURE",callback_data=f"{prefix}:yes:{chat_id}:{active.code}"),InlineKeyboardButton("↩️ KEEP PLAYING",callback_data=f"{prefix}:keep:{chat_id}:{active.code}")]])
    await q.edit_message_text("🚨 <b>FINAL CONFIRMATION</b>\n\n⚠️ Do you really want to terminate this match?\n\n🏏 This will end the ongoing game and finalize its results.",parse_mode="HTML",reply_markup=kb)

async def team_end_callback(update,context):
    q=update.callback_query
    try: _,choice,chat_text,code=q.data.split(":",3); chat_id=int(chat_text)
    except Exception: await q.answer("Invalid confirmation.",show_alert=True); return
    tm=TEAM_MATCHES.get(chat_id)
    if not tm or tm.code!=code or tm.phase=="finished": await q.answer("This match is no longer active.",show_alert=True); return
    allowed=q.from_user.id==tm.host_id
    if not allowed:
        try: allowed=(await context.bot.get_chat_member(chat_id,q.from_user.id)).status in ("administrator","creator")
        except Exception: allowed=False
    if not allowed: await q.answer("Only Host or group admins can confirm.",show_alert=True); return
    await q.answer()
    if choice=="keep": await q.edit_message_text("↩️ <b>Match continues. End-match cancelled.</b>",parse_mode="HTML"); return
    if choice=="ask": await _endmatch_second_confirmation(q,context,tm,"teamend",chat_id); return
    if choice!="yes": return
    tm.phase = "finished"
    for uid, pending in list(PENDING_TEAM_DM.items()):
        if pending[0] == tm.chat_id and pending[1] == tm.code:
            PENDING_TEAM_DM.pop(uid, None)
    for job in context.job_queue.jobs():
        if job.name and job.name.startswith(f"team-{tm.chat_id}-"):
            job.schedule_removal()
    TEAM_MATCHES.pop(chat_id, None)
    await q.edit_message_text(f"🏁 Match ended by {mention(q.from_user.id, q.from_user.full_name)}", parse_mode="HTML")

async def endmatch_callback(update, context):
    q=update.callback_query
    try: _,choice,chat_text,code=q.data.split(":",3); chat_id=int(chat_text)
    except Exception: await q.answer("Invalid confirmation.",show_alert=True); return
    match=MATCHES.get(chat_id)
    if not match or match.code!=code or match.phase=="finished": await q.answer("This match is no longer active.",show_alert=True); return
    uid=q.from_user.id
    allowed=uid==match.host_id or uid==OWNER_ID or uid in SUDOS
    if not allowed:
        try: allowed=(await context.bot.get_chat_member(chat_id,uid)).status in ("administrator","creator")
        except Exception: allowed=False
    if not allowed: await q.answer("Only a group admin or the match host can confirm.",show_alert=True); return
    await q.answer()
    if choice=="keep": await q.edit_message_text("↩️ <b>Match continues. End-match cancelled.</b>",parse_mode="HTML"); return
    if choice=="ask": await _endmatch_second_confirmation(q,context,match,"endmatch",chat_id); return
    if choice!="yes": return
    cancel_match_jobs(context, match.chat_id)
    match.phase = "finished"
    match.turn_id += 1
    for uid, pending in list(PENDING_DM.items()):
        if pending[0] == match.chat_id:
            PENDING_DM.pop(uid, None)
    MATCHES.pop(chat_id, None)
    await q.edit_message_text(f"🏁 Match ended by {mention(q.from_user.id, q.from_user.full_name)}", parse_mode="HTML")


# ---------------- PERSISTENT AUCTION SYSTEM ----------------

def _auction_money(value):
    """Format amounts in Indian currency units without duplicated symbols."""
    amount = int(value or 0)
    if amount >= 10_000_000:
        label = f"{amount / 10_000_000:.2f}".rstrip("0").rstrip(".")
        return f"₹{label} Crore"
    if amount >= 100_000:
        label = f"{amount / 100_000:.2f}".rstrip("0").rstrip(".")
        return f"₹{label} Lakh"
    return f"₹{amount:,}" if amount >= 1_000 else f"₹{amount}"


def _auction_schedule_timer(context, chat_id, auction_id, player_id, seconds=20):
    """Start a fresh 20-second window; token invalidates any older timer callback."""
    seconds = 20
    conn = _auction_db()
    try:
        row = conn.execute("SELECT timer_token FROM auctions WHERE auction_id=?", (auction_id,)).fetchone()
        if not row:
            return
        token = int(row["timer_token"] or 0) + 1
        conn.execute("UPDATE auctions SET countdown=20,timer_token=?,timer_deadline=? WHERE auction_id=?",
                     (token, time.time() + seconds, auction_id))
        conn.commit()
    finally:
        conn.close()
    names = {f"auction-{auction_id}-{player_id}",
             f"auction-{auction_id}-{player_id}-15",
             f"auction-{auction_id}-{player_id}-10",
             f"auction-{auction_id}-{player_id}-once",
             f"auction-{auction_id}-{player_id}-twice"}
    for job in context.job_queue.jobs():
        if job.name in names:
            job.schedule_removal()
    for warning, suffix, stage in ((15, "15", "15"), (10, "10", "10"), (3, "once", "once"), (2, "twice", "twice")):
        context.job_queue.run_once(
            auction_warning_job, seconds-warning,
            data={"chat_id":chat_id,"auction_id":auction_id,"player_id":player_id,"stage":stage,"token":token},
            name=f"auction-{auction_id}-{player_id}-{suffix}"
        )
    context.job_queue.run_once(
        auction_countdown_job, seconds,
        data={"chat_id":chat_id,"auction_id":auction_id,"player_id":player_id,"token":token},
        name=f"auction-{auction_id}-{player_id}"
    )


async def auction_warning_job(context):
    data = context.job.data
    conn = _auction_db()
    try:
        auc = conn.execute("SELECT status,current_player_id,timer_token,timer_deadline FROM auctions WHERE auction_id=?",
                           (data["auction_id"],)).fetchone()
        if (not auc or auc["status"] != "live" or auc["current_player_id"] != data["player_id"]
                or int(auc["timer_token"] or 0) != int(data.get("token", -1))
                or not auc["timer_deadline"] or auc["timer_deadline"] <= time.time()):
            return
        stage = data["stage"]
    finally:
        conn.close()
    captions = {
        "15": "⏳ <b>15 SECONDS LEFT!</b>",
        "10": "⏳ <b>10 SECONDS LEFT!</b>",
        "once": "🔨 <b>Going Once !!</b>",
        "twice": "🔨 <b>Going Twice !!</b>",
    }
    await context.bot.send_message(data["chat_id"], captions.get(stage, "⏳ Countdown"), parse_mode="HTML")


async def _close_auction_pool(context, chat_id, auction_id):
    conn = _auction_db()
    try:
        row = conn.execute("SELECT pool_message_id FROM auctions WHERE auction_id=?", (auction_id,)).fetchone()
        pool_id = row["pool_message_id"] if row else None
        conn.execute("UPDATE auctions SET pool_message_id=NULL WHERE auction_id=?", (auction_id,))
        conn.commit()
    finally:
        conn.close()
    for job in context.job_queue.jobs():
        if job.name == f"auction-pool-{auction_id}":
            job.schedule_removal()
    if pool_id:
        await safe_delete(context.bot, chat_id, pool_id)


# Auction data shares the persistent stats SQLite database.
def _auction_db():
    conn = sqlite3.connect(STATS_DB_FILE, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("""CREATE TABLE IF NOT EXISTS auctions (
        auction_id INTEGER PRIMARY KEY AUTOINCREMENT,
        chat_id INTEGER NOT NULL,
        name TEXT NOT NULL,
        purse INTEGER NOT NULL DEFAULT 10000000,
        squad_limit INTEGER NOT NULL DEFAULT 15,
        countdown INTEGER NOT NULL DEFAULT 20,
        impact_chances INTEGER NOT NULL DEFAULT 1,
        rebat_chances INTEGER NOT NULL DEFAULT 1,
        chance_mode TEXT NOT NULL DEFAULT 'separate',
        status TEXT NOT NULL DEFAULT 'setup',
        current_player_id INTEGER,
        current_bid INTEGER NOT NULL DEFAULT 0,
        current_bidder TEXT NOT NULL DEFAULT '',
        player_set TEXT NOT NULL DEFAULT 'A',
        created_by INTEGER NOT NULL,
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        UNIQUE(chat_id, name)
    )""")
    # Safe migration for databases created by earlier bot versions.
    auction_columns = {row[1] for row in conn.execute("PRAGMA table_info(auctions)").fetchall()}
    if "current_bidder_id" not in auction_columns:
        conn.execute("ALTER TABLE auctions ADD COLUMN current_bidder_id INTEGER")
    for col, ddl in {
        "team_slots": "INTEGER NOT NULL DEFAULT 2",
        "retentions": "INTEGER NOT NULL DEFAULT 0",
        "player_entry_mode": "TEXT NOT NULL DEFAULT 'manual'",
        "setup_step": "INTEGER NOT NULL DEFAULT 0",
        "base_price": "INTEGER NOT NULL DEFAULT 200000",
        "pool_message_id": "INTEGER",
        "current_message_id": "INTEGER",
        "remaining_seconds": "INTEGER",
        "paused_at": "REAL",
        "timer_token": "INTEGER NOT NULL DEFAULT 0",
        "timer_deadline": "REAL",
        "set_order": "TEXT NOT NULL DEFAULT 'A'",
        "unsold_round": "INTEGER NOT NULL DEFAULT 0",
    }.items():
        if col not in auction_columns:
            conn.execute(f"ALTER TABLE auctions ADD COLUMN {col} {ddl}")
    conn.execute("""CREATE TABLE IF NOT EXISTS auction_teams (
        auction_id INTEGER NOT NULL,
        team TEXT NOT NULL,
        captain_id INTEGER,
        captain_name TEXT NOT NULL DEFAULT '',
        vc_id INTEGER,
        vc_name TEXT NOT NULL DEFAULT '',
        team_code TEXT NOT NULL DEFAULT '',
        purse_left INTEGER NOT NULL,
        impact_left INTEGER NOT NULL DEFAULT 1,
        rebat_left INTEGER NOT NULL DEFAULT 1,
        PRIMARY KEY(auction_id, team)
    )""")
    team_cols = {row[1] for row in conn.execute("PRAGMA table_info(auction_teams)").fetchall()}
    if "team_code" not in team_cols:
        conn.execute("ALTER TABLE auction_teams ADD COLUMN team_code TEXT NOT NULL DEFAULT ''")
    if "logo_file_id" not in team_cols:
        conn.execute("ALTER TABLE auction_teams ADD COLUMN logo_file_id TEXT NOT NULL DEFAULT ''")
    conn.execute("""CREATE TABLE IF NOT EXISTS auction_players (
        auction_id INTEGER NOT NULL,
        user_id INTEGER NOT NULL,
        username TEXT NOT NULL DEFAULT '',
        player_name TEXT NOT NULL,
        player_set TEXT NOT NULL DEFAULT 'A',
        base_price INTEGER NOT NULL DEFAULT 100,
        status TEXT NOT NULL DEFAULT 'available',
        team TEXT NOT NULL DEFAULT '',
        sold_price INTEGER NOT NULL DEFAULT 0,
        retained INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY(auction_id, user_id)
    )""")
    conn.execute("""CREATE TABLE IF NOT EXISTS auction_bidders (
        auction_id INTEGER NOT NULL,
        user_id INTEGER NOT NULL,
        PRIMARY KEY(auction_id, user_id)
    )""")
    conn.execute("""CREATE TABLE IF NOT EXISTS auction_trades (
        trade_id INTEGER PRIMARY KEY AUTOINCREMENT,
        auction_id INTEGER NOT NULL,
        from_team TEXT NOT NULL,
        to_team TEXT NOT NULL,
        player_id INTEGER NOT NULL,
        from_approved INTEGER NOT NULL DEFAULT 0,
        to_approved INTEGER NOT NULL DEFAULT 0,
        status TEXT NOT NULL DEFAULT 'pending'
    )""")
    conn.commit()
    return conn


def _auction_admin(uid):
    return uid == OWNER_ID or uid in SUDOS


def _active_auction(conn, chat_id, auction_name=None):
    if auction_name:
        return conn.execute(
            "SELECT * FROM auctions WHERE chat_id=? AND lower(name)=lower(?)",
            (chat_id, auction_name)
        ).fetchone()
    return conn.execute(
        "SELECT * FROM auctions WHERE chat_id=? AND status NOT IN ('completed','cancelled') ORDER BY auction_id DESC LIMIT 1",
        (chat_id,)
    ).fetchone()


def _auction_team_for_user(conn, auction_id, uid):
    return conn.execute(
        "SELECT * FROM auction_teams WHERE auction_id=? AND (captain_id=? OR vc_id=?)",
        (auction_id, uid, uid)
    ).fetchone()


async def _auction_wizard_prompt(chat_id, context, text, rows):
    kb = [[InlineKeyboardButton(label, callback_data=data) for label, data in row] for row in rows]
    await context.bot.send_message(chat_id, text, reply_markup=InlineKeyboardMarkup(
        kb + [[InlineKeyboardButton("❌ CANCEL AUCTION", callback_data="aucflow:cancel")]]
    ), parse_mode="HTML")


def _auction_money(value):
    """Format auction values with lakh/crore units and one rupee symbol."""
    try:
        amount = int(float(value or 0))
    except (TypeError, ValueError):
        amount = 0
    if amount >= 10_000_000:
        label = f"{amount / 10_000_000:.2f}".rstrip("0").rstrip(".")
        return f"₹{label} Crore"
    if amount >= 100_000:
        label = f"{amount / 100_000:.2f}".rstrip("0").rstrip(".")
        return f"₹{label} Lakh"
    return f"₹{amount:,}" if amount >= 1_000 else f"₹{amount}"


async def _auction_pool_text(auction_id, page=0):
    conn = _auction_db()
    try:
        auc = conn.execute("SELECT * FROM auctions WHERE auction_id=?", (auction_id,)).fetchone()
        if not auc:
            return None
        # Captains are part of their teams, not part of the remaining auction pool.
        players = conn.execute(
            "SELECT player_name, username, user_id, player_set, retained FROM auction_players "
            "WHERE auction_id=? AND status='available' "
            "AND user_id NOT IN (SELECT captain_id FROM auction_teams "
            "WHERE auction_id=? AND captain_id IS NOT NULL) "
            "ORDER BY player_name COLLATE NOCASE, user_id",
            (auction_id, auction_id)
        ).fetchall()
        teams = conn.execute(
            "SELECT team,team_code,captain_id,captain_name,purse_left FROM auction_teams WHERE auction_id=? ORDER BY team",
            (auction_id,)
        ).fetchall()
        total = len(players)
        page_size = 25
        page = max(0, min(int(page), max(0, (total - 1) // page_size)))
        shown = players[page * page_size:(page + 1) * page_size]
        configured_team_slots = int(auc['team_slots'] or 0)
        assigned_captains = sum(1 for t in teams if t['captain_id'])
        lines = [f"🔨 <b>AUCTION LOBBY — {esc(auc['name'])}</b>",
                 f"╰• {configured_team_slots} Teams · {auc['squad_limit']}-a-side · {_auction_money(auc['purse'])} purse",
                 "", "📍 <b>SETUP</b>",
                 f"     Retentions: {auc['retentions']} · Base: {_auction_money(auc['base_price'])}",
                 f"     Entry: {esc((auc['player_entry_mode'] or 'manual').upper())}", "",
                 f"🧢 <b>CAPTAINS · {assigned_captains}/{configured_team_slots}</b>"]
        captain_lines=[]
        for i,t in enumerate(teams,1):
            if t['captain_id']:
                captain_lines.append(f"{i}. 👑 {mention(t['captain_id'], t['captain_name'] or 'Captain')} — {esc(t['team_code'] or t['team'])}")
        lines.append("\n".join(captain_lines) if captain_lines else "No captains yet.")
        lines += ["", f"👥 <b>PLAYER POOL · {total}</b>"]
        if shown:
            for i, player in enumerate(shown, page * page_size + 1):
                lines.append(f"{i}. {mention(player['user_id'], player['player_name'])}")
        else:
            lines.append("No players registered yet. Use /register or staff additions.")
        if total > page_size:
            lines.append(f"\nPage {page+1}/{(total+page_size-1)//page_size}")
        return "\n".join(lines), total, page
    finally:
        conn.close()


async def _send_auction_pool(context, chat_id, auction_id, old_message_id=None, page=0, rotate=False):
    """Keep the current pool post in place for live edits; rotate it only on the 2-hour job."""
    payload = await _auction_pool_text(auction_id, page)
    if not payload:
        return
    text, total, page = payload
    buttons = []
    nav = []
    pages = (total + 24) // 25
    if page > 0:
        nav.append(InlineKeyboardButton("◀️ Previous", callback_data=f"auctionpool:{auction_id}:{page-1}:page"))
    if page + 1 < pages:
        nav.append(InlineKeyboardButton("Next ➡️", callback_data=f"auctionpool:{auction_id}:{page+1}:page"))
    if nav:
        buttons.append(nav)
    buttons.append([InlineKeyboardButton("➕ REGISTER", callback_data=f"auctionpool:{auction_id}:{page}:register")])
    buttons.append([InlineKeyboardButton("🔨 START AUCTION", callback_data=f"auctionpool:{auction_id}:{page}:start")])
    markup = InlineKeyboardMarkup(buttons)

    # Normal updates (new registration/player/captain change/page navigation) edit the
    # existing post, so no extra pool messages are created and its pin remains intact.
    if old_message_id and not rotate:
        try:
            await context.bot.edit_message_text(
                chat_id=chat_id, message_id=old_message_id, text=text,
                parse_mode="HTML", reply_markup=markup
            )
            return
        except Exception as exc:
            # If Telegram says the content is unchanged, the existing message is already correct.
            if "message is not modified" in str(exc).lower():
                return
            log.warning("Could not edit auction pool message %s: %s", old_message_id, exc)
            # If the old post was deleted/inaccessible, recreate it below.

    # Rotation is reserved for the scheduled two-hour refresh.
    if old_message_id and rotate:
        try:
            await context.bot.unpin_chat_message(chat_id=chat_id, message_id=old_message_id)
        except Exception:
            pass
        try:
            await context.bot.delete_message(chat_id=chat_id, message_id=old_message_id)
        except Exception:
            pass

    sent = await context.bot.send_message(
        chat_id=chat_id, text=text, parse_mode="HTML", reply_markup=markup
    )
    try:
        await context.bot.pin_chat_message(
            chat_id=chat_id, message_id=sent.message_id, disable_notification=True
        )
    except Exception:
        log.exception("Could not pin auction pool message")
    conn = _auction_db()
    try:
        conn.execute(
            "UPDATE auctions SET pool_message_id=? WHERE auction_id=?",
            (sent.message_id, auction_id)
        )
        conn.commit()
    finally:
        conn.close()


async def _auto_import_auction_members(chat_id, auction_id):
    """Import visible group members using the configured, authorized Pyrogram user session."""
    if not (PYROGRAM_API_ID and PYROGRAM_API_HASH and PYROGRAM_SESSION):
        return 0, "AUTO member import needs API_ID, API_HASH and SESSION_STRING environment variables."
    try:
        from pyrogram import Client
        api_id = int(PYROGRAM_API_ID)
    except Exception as exc:
        return 0, f"Pyrogram is unavailable or API_ID is invalid ({type(exc).__name__})."
    client = Client("spidey_auto_member_import", api_id=api_id,
                    api_hash=PYROGRAM_API_HASH, session_string=PYROGRAM_SESSION,
                    no_updates=True)
    imported = 0
    try:
        await client.start()
        conn = _auction_db()
        try:
            auc = conn.execute("SELECT base_price FROM auctions WHERE auction_id=? AND chat_id=?", (auction_id, chat_id)).fetchone()
            if not auc:
                return 0, "Auction was not found in this group."
            async for member in client.get_chat_members(chat_id):
                user = getattr(member, "user", None)
                if not user or getattr(user, "is_bot", False) or getattr(user, "is_deleted", False):
                    continue
                uid = int(user.id)
                name = (getattr(user, "first_name", "") or "")
                last = getattr(user, "last_name", None)
                if last: name += " " + last
                name = name.strip() or f"Player {uid}"
                username = getattr(user, "username", None) or ""
                conn.execute(
                    """INSERT OR IGNORE INTO auction_players(auction_id,user_id,username,player_name,player_set,base_price,status)
                       VALUES(?,?,?,?, 'A', ?, 'available')""",
                    (auction_id, uid, username, name, int(auc["base_price"]))
                )
                if conn.execute("SELECT changes()").fetchone()[0]:
                    imported += 1
            conn.commit()
        finally:
            conn.close()
        return imported, None
    except Exception as exc:
        # Keep the full traceback in hosting logs so AUTO-import failures can be diagnosed.
        log.exception("AUTO auction member import failed (%s): %s", type(exc).__name__, str(exc)[:500])
        return imported, f"Member import failed ({type(exc).__name__}); check hosting logs for the exact cause."
    finally:
        try:
            await client.stop()
        except Exception:
            pass


async def auction_pool_callback(update, context):
    q = update.callback_query
    try:
        _, aid_s, page_s, action = q.data.split(":", 3)
        auction_id, page = int(aid_s), int(page_s)
    except Exception:
        await q.answer("Invalid pool action.", show_alert=True); return
    conn = _auction_db()
    try:
        auc = conn.execute("SELECT * FROM auctions WHERE auction_id=? AND chat_id=?", (auction_id, q.message.chat_id)).fetchone()
    finally:
        conn.close()
    if not auc:
        await q.answer("This auction is not active in this group.", show_alert=True); return
    if action == "register":
        if q.from_user.is_bot:
            await q.answer("Bots cannot register.", show_alert=True); return
        conn = _auction_db()
        try:
            conn.execute("INSERT OR IGNORE INTO auction_players(auction_id,user_id,username,player_name,player_set,base_price,status) VALUES(?,?,?,?, 'A', ?, 'available')",
                         (auction_id, q.from_user.id, q.from_user.username or "", q.from_user.full_name, int(auc["base_price"])))
            changed = conn.execute("SELECT changes()").fetchone()[0]
            conn.commit()
        finally:
            conn.close()
        await q.answer("Registered in the player pool!" if changed else "You are already registered.", show_alert=True)
        old_id = q.message.message_id
        await _send_auction_pool(context, q.message.chat_id, auction_id, old_id, page)
        return
    if action == "page":
        await q.answer()
        await _send_auction_pool(context, q.message.chat_id, auction_id, q.message.message_id, page)
        return
    if action == "start":
        if not _auction_admin(q.from_user.id):
            await q.answer("Only Owner/Sudo can start this auction.", show_alert=True); return
        await q.answer()
        await startauc_cmd_from_pool(q, context, auction_id)
        return
    await q.answer()


async def startauc_cmd_from_pool(q, context, auction_id):
    conn = _auction_db()
    try:
        auc = conn.execute("SELECT * FROM auctions WHERE auction_id=? AND chat_id=?", (auction_id, q.message.chat_id)).fetchone()
        if not auc or auc["status"] not in ("setup", "live"):
            await q.message.reply_text("This auction cannot be started."); return
        teams = conn.execute("SELECT COUNT(*) FROM auction_teams WHERE auction_id=?", (auction_id,)).fetchone()[0]
        players = conn.execute("SELECT COUNT(*) FROM auction_players WHERE auction_id=? AND status='available' AND retained=0", (auction_id,)).fetchone()[0]
        if teams < 2 or players < 1:
            await q.message.reply_text("Add at least 2 teams and 1 available player before starting."); return
        conn.execute("UPDATE auctions SET status='live' WHERE auction_id=?", (auction_id,))
        conn.commit()
    finally:
        conn.close()
    await _close_auction_pool(context, q.message.chat_id, auction_id)
    result = await _auction_next_player(q.message.chat_id, context)
    if result:
        await q.message.reply_text(result, parse_mode="HTML")


async def auction_pool_refresh_job(context):
    data = context.job.data
    chat_id, auction_id = data["chat_id"], data["auction_id"]
    conn = _auction_db()
    try:
        auc = conn.execute("SELECT status,pool_message_id FROM auctions WHERE auction_id=?", (auction_id,)).fetchone()
        if not auc or auc["status"] in ("completed", "cancelled"):
            context.job.schedule_removal()
            return
        old_id = auc["pool_message_id"] if "pool_message_id" in auc.keys() else None
    finally:
        conn.close()
    await _send_auction_pool(context, chat_id, auction_id, old_id)


def _schedule_auction_pool(context, chat_id, auction_id):
    for job in context.job_queue.jobs():
        if job.name == f"auction-pool-{auction_id}":
            job.schedule_removal()
    context.job_queue.run_repeating(
        auction_pool_refresh_job, interval=7200, first=7200,
        data={"chat_id": chat_id, "auction_id": auction_id},
        name=f"auction-pool-{auction_id}"
    )


def _auction_wizard_store(context):
    return context.application.bot_data.setdefault("auction_wizards", {})


def _auction_wizard_get(context, user_id):
    return _auction_wizard_store(context).get(int(user_id))


async def setupauction_cmd(update, context):
    if not update.effective_chat or update.effective_chat.type not in (ChatType.GROUP, ChatType.SUPERGROUP):
        await update.effective_message.reply_text("/setupauction works only in a group."); return
    if not _auction_admin(update.effective_user.id):
        await update.effective_message.reply_text("Only Owner/Sudo can create an auction."); return
    conn = _auction_db()
    try:
        existing = conn.execute("SELECT name FROM auctions WHERE chat_id=? AND status NOT IN ('completed','cancelled') LIMIT 1", (update.effective_chat.id,)).fetchone()
    finally:
        conn.close()
    if existing:
        await update.effective_message.reply_text(f"This group already has an active auction: {esc(existing['name'])}", parse_mode="HTML"); return
    _auction_wizard_store(context)[update.effective_user.id] = {"chat_id": update.effective_chat.id, "step": 1}
    await _auction_wizard_prompt(update.effective_chat.id, context,
        "🔨 <b>AUCTION SETUP</b>\n📝 STEP 1 OF 6 — AUCTION NAME\n\nEnter a unique auction name.", [])



async def active_cmd(update, context):
    if not update.effective_chat:
        return
    conn = _auction_db()
    try:
        auc = _active_auction(conn, update.effective_chat.id)
    finally:
        conn.close()
    if not auc:
        await update.effective_message.reply_text("No active auction in this group.")
        return
    await update.effective_message.reply_text(
        f"🔨 <b>ACTIVE AUCTION</b>\n\n🆔 Auction ID: <code>{auc['auction_id']}</code>\n🏆 Name: <b>{esc(auc['name'])}</b>",
        parse_mode="HTML")


async def auction_setup_menu(update, context):
    q = update.callback_query
    if not _auction_admin(q.from_user.id):
        await q.answer("Only Owner/Sudo can create an auction.", show_alert=True)
        return
    chat_id = q.message.chat_id
    conn = _auction_db()
    try:
        existing = conn.execute("SELECT name FROM auctions WHERE chat_id=? AND status NOT IN ('completed','cancelled') LIMIT 1", (chat_id,)).fetchone()
    finally:
        conn.close()
    if existing:
        await q.answer(f"This group already has an active auction: {existing['name']}", show_alert=True)
        return
    _auction_wizard_store(context)[q.from_user.id] = {"chat_id": chat_id, "step": 1}
    await q.answer()
    await _auction_wizard_prompt(chat_id, context,
        "🔨 <b>AUCTION SETUP</b>\n📝 STEP 1 OF 6 — AUCTION NAME\n\n"
        "Let's get your auction started!\n🏆 Enter a unique name for your auction.\n"
        "✍️ Send the Auction Name below.", [])


async def auction_wizard_callback(update, context):
    q = update.callback_query
    # Acknowledge the tap immediately; send visible feedback for each outcome.
    try:
        await q.answer()
    except Exception:
        log.exception("Could not acknowledge auction wizard callback")

    if not _auction_admin(q.from_user.id):
        await q.message.reply_text("⛔ Only Owner/Sudo can use this auction setup.")
        return

    action = q.data.partition(":")[2]
    wiz = _auction_wizard_get(context, q.from_user.id)

    if action == "cancel":
        _auction_wizard_store(context).pop(q.from_user.id, None)
        try:
            await q.edit_message_text("❌ Auction setup cancelled.")
        except Exception:
            await q.message.reply_text("❌ Auction setup cancelled.")
        return

    if not wiz:
        await q.message.reply_text("⚠️ No active auction setup for your account. Start again with /setupauction.")
        return

    chat_id = int(wiz["chat_id"])

    if action.startswith("teams:"):
        value = action.split(":", 1)[1]
        if value == "custom":
            wiz["step"] = "teams_custom"
            await q.message.reply_text("✏️ Send team slots (2–30).")
            return
        count = int(value)
        wiz["team_slots"] = count
        wiz["step"] = 3
        await _auction_wizard_prompt(
            chat_id, context,
            f"🔨 <b>AUCTION SETUP</b>\n👥 STEP 3 OF 6 — SQUAD SIZE\n╰• {count} Teams\n\n"
            "🏏 Choose players per team, captain included · 2–31.",
            [[(str(n), f"aucflow:squad:{n}") for n in (2, 4, 6, 8, 10)],
             [(str(n), f"aucflow:squad:{n}") for n in (12, 14, 16, 20, 30)],
             [("✏️ Custom", "aucflow:squad:custom")]]
        )
    elif action.startswith("squad:"):
        value = action.split(":", 1)[1]
        if value == "custom":
            wiz["step"] = "squad_custom"
            await q.message.reply_text("✏️ Send squad size (2–31).")
            return
        wiz["squad_size"] = int(value)
        wiz["step"] = 4
        await _auction_wizard_prompt(
            chat_id, context,
            f"🔨 <b>AUCTION SETUP</b>\n🔒 STEP 4 OF 6 — RETENTIONS\n"
            f"╰• 👥 Total Teams: {wiz['team_slots']}\n╰• 🏏 Squad Size: {wiz['squad_size']}-a-side\n\n"
            "🔁 Choose the number of players each team can retain before the auction.",
            [[(str(n), f"aucflow:ret:{n}") for n in range(7)]]
        )
    elif action.startswith("ret:"):
        wiz["retentions"] = int(action.split(":", 1)[1])
        wiz["step"] = 5
        await _auction_wizard_prompt(
            chat_id, context,
            "🔨 <b>AUCTION SETUP</b>\n⚡ STEP 5 OF 6 — REBAT & IMPACT SETTINGS\n\n"
            "Choose how Rebat and Impact chances will work for each team.",
            [[("🔄 Separate Chances", "aucflow:mode:separate"), ("⚡ Shared Chances", "aucflow:mode:anyone")],
             [("🚫 Disable", "aucflow:mode:disable")]]
        )
    elif action.startswith("mode:"):
        mode = action.split(":", 1)[1]
        wiz["chance_mode"] = mode
        if mode == "disable":
            wiz["impact"] = wiz["rebat"] = 0
            await _auction_entry_step(chat_id, context, wiz)
        elif mode == "separate":
            wiz["step"] = "impact_count"
            await q.message.reply_text("⚡ Send Impact chances per team (0–6).")
        elif mode == "anyone":
            wiz["step"] = "shared_count"
            await q.message.reply_text("🎟 Send shared chances per team (0–6). Either Rebat OR Impact can use these chances.")
        else:
            await q.message.reply_text("⚠️ Invalid chance mode. Restart with /setupauction.")
    elif action.startswith("entry:"):
        mode = action.split(":", 1)[1]
        if mode not in ("auto", "manual") or wiz.get("step") != 6:
            await q.message.reply_text("⚠️ This player-entry selection has expired. Restart with /setupauction.")
            return

        conn = _auction_db()
        try:
            existing = conn.execute(
                "SELECT name FROM auctions WHERE chat_id=? "
                "AND status NOT IN ('completed','cancelled') LIMIT 1", (chat_id,)
            ).fetchone()
            if existing:
                await q.message.reply_text(
                    f"⚠️ This group already has an active auction: {esc(existing['name'])}",
                    parse_mode="HTML"
                )
                return

            conn.execute(
                """INSERT INTO auctions(chat_id,name,created_by,team_slots,squad_limit,retentions,
                    impact_chances,rebat_chances,chance_mode,player_set,status,player_entry_mode)
                   VALUES(?,?,?,?,?,?,?,?,?,?, 'setup', ?)""",
                (chat_id, wiz["name"], q.from_user.id, wiz["team_slots"], wiz["squad_size"],
                 wiz["retentions"], wiz.get("impact", 1), wiz.get("rebat", 1),
                 wiz["chance_mode"], "A", mode)
            )
            conn.commit()
            pool_row = conn.execute(
                "SELECT auction_id FROM auctions WHERE chat_id=? AND lower(name)=lower(?) "
                "ORDER BY auction_id DESC LIMIT 1", (chat_id, wiz["name"])
            ).fetchone()
            if not pool_row:
                raise RuntimeError("Auction row was not created.")
            pool_auc_id = int(pool_row["auction_id"])
            # Every newly-created auction automatically becomes the active tournament.
            tour_conn = _stats_db()
            try:
                tour_conn.execute("UPDATE tournaments SET status='closed' WHERE status='active'")
                tour_conn.execute("INSERT INTO tournaments(name,created_by,auction_id) VALUES(?,?,?)",
                                  (wiz["name"], q.from_user.id, pool_auc_id))
                tour_conn.commit()
            finally:
                tour_conn.close()
        except sqlite3.IntegrityError:
            await q.message.reply_text("⚠️ Auction name already exists in this group.")
            return
        except Exception:
            log.exception("Could not save auction wizard selection")
            await q.message.reply_text("❌ Auction setup could not be saved. Check bot logs and try again.")
            return
        finally:
            conn.close()

        _auction_wizard_store(context).pop(q.from_user.id, None)
        completion = (
            f"✅ <b>Auction setup completed!</b>\n\n🏆 Name: {esc(wiz['name'])}\n"
            f"👥 Teams: {wiz['team_slots']}\n🏏 Squad Size: {wiz['squad_size']}\n"
            f"🔒 Retentions: {wiz['retentions']}\n⚡ Chance Mode: {esc(wiz['chance_mode'])}\n"
            f"👤 Player Entry: {mode.upper()}"
        )
        try:
            await q.edit_message_text(completion, parse_mode="HTML")
        except Exception:
            log.exception("Could not edit auction wizard completion message")
            await q.message.reply_text(completion, parse_mode="HTML")

        import_note = ""
        if mode == "auto":
            await q.message.reply_text("⏳ AUTO MODE: importing available group members into the player pool…")
            imported, import_error = await _auto_import_auction_members(chat_id, pool_auc_id)
            import_note = f"\n⚡ AUTO imported: {imported} member(s)."
            if import_error:
                import_note += f"\n⚠️ {esc(import_error)}"

        await q.message.reply_text(f"👥 Player pool is ready.{import_note}", parse_mode="HTML")
        await _send_auction_pool(context, chat_id, pool_auc_id)
        _schedule_auction_pool(context, chat_id, pool_auc_id)
    else:
        await q.message.reply_text("⚠️ Unknown auction setup action. Restart with /setupauction.")


async def _auction_entry_step(chat_id, context, wiz):
    wiz["step"] = 6
    await _auction_wizard_prompt(chat_id, context,
        "🔨 <b>AUCTION SETUP</b>\n👤 STEP 6 OF 6 — PLAYER ENTRY\n"
        f"╰• 👥 Total Teams: {wiz['team_slots']}\n╰• 🏏 Squad Size: {wiz['squad_size']}-a-side\n\n"
        "⚡ <b>AUTO MODE</b> — Add available tracked group members, excluding bots and deleted accounts.\n\n"
        "✍️ <b>MANUAL MODE</b> — Only /register or staff additions.",
        [[("⚡ AUTO", "aucflow:entry:auto"), ("✍️ MANUAL", "aucflow:entry:manual")]])


async def auction_wizard_text(update, context):
    wiz = _auction_wizard_get(context, update.effective_user.id)
    if not wiz or update.effective_chat.id != wiz.get("chat_id"):
        return
    if not _auction_admin(update.effective_user.id):
        return
    value = (update.effective_message.text or "").strip()
    step = wiz.get("step")
    if step == 1:
        if not value or len(value) > 64:
            await update.effective_message.reply_text("Please send a valid auction name (1–64 characters).")
            return
        wiz["name"] = value
        wiz["step"] = 2
        await _auction_wizard_prompt(wiz["chat_id"], context,
            f"✅ Auction named: {esc(value)}\n\n🔨 <b>AUCTION SETUP</b>\n👥 STEP 2 OF 6 — TEAM SLOTS\n\n"
            "🏏 Choose how many teams will participate in this auction.\n\n👑 Choose Captain Slots below.",
            [[(str(n), f"aucflow:teams:{n}") for n in (2,4,6,8,10)],
             [(str(n), f"aucflow:teams:{n}") for n in (12,14,16,20,30)],
             [("✏️ Custom", "aucflow:teams:custom")]])
    elif step in ("teams_custom", "squad_custom"):
        try: n = int(value)
        except ValueError:
            await update.effective_message.reply_text("Please send a number.")
            return
        if step == "teams_custom":
            if not 2 <= n <= 30:
                await update.effective_message.reply_text("Team slots must be 2–30.")
                return
            wiz["team_slots"] = n
            wiz["step"] = 3
            await _auction_wizard_prompt(wiz["chat_id"], context,
                f"🔨 <b>AUCTION SETUP</b>\n👥 STEP 3 OF 6 — SQUAD SIZE\n╰• {n} Teams\n\n"
                "🏏 Choose players per team, captain included · 2–31.",
                [[(str(x), f"aucflow:squad:{x}") for x in (2,4,6,8,10)],
                 [(str(x), f"aucflow:squad:{x}") for x in (12,14,16,20,30)],
                 [("✏️ Custom", "aucflow:squad:custom")]])
        else:
            if not 2 <= n <= 31:
                await update.effective_message.reply_text("Squad size must be 2–31.")
                return
            wiz["squad_size"] = n
            wiz["step"] = 4
            await _auction_wizard_prompt(wiz["chat_id"], context,
                f"🔨 <b>AUCTION SETUP</b>\n🔒 STEP 4 OF 6 — RETENTIONS\n╰• 👥 Total Teams: {wiz['team_slots']}\n"
                f"╰• 🏏 Squad Size: {n}-a-side\n\n🔁 Choose the number of players each team can retain before the auction.",
                [[(str(x), f"aucflow:ret:{x}") for x in range(7)]])
    elif step in ("impact_count", "shared_count", "rebat_count"):
        try: n = int(value)
        except ValueError:
            await update.effective_message.reply_text("Send a whole number from 0 to 6.")
            return
        if not 0 <= n <= 6:
            await update.effective_message.reply_text("Chances must be between 0 and 6.")
            return
        if step == "impact_count":
            wiz["impact"] = n
            wiz["step"] = "rebat_count"
            await update.effective_message.reply_text("🎟 Send Rebat chances per team (0–6).")
        elif step == "rebat_count":
            wiz["rebat"] = n
            await _auction_entry_step(wiz["chat_id"], context, wiz)
        else:
            wiz["impact"] = wiz["rebat"] = n
            await _auction_entry_step(wiz["chat_id"], context, wiz)


async def register_auction_player_cmd(update, context):
    msg = update.effective_message
    if not update.effective_chat or update.effective_chat.type not in (ChatType.GROUP, ChatType.SUPERGROUP):
        await msg.reply_text("/register works in the auction group."); return
    conn = _auction_db()
    try:
        auc = _active_auction(conn, update.effective_chat.id)
        if not auc:
            await msg.reply_text("No active auction in this group."); return
        if auc["status"] in ("live", "paused") or auc["current_player_id"]:
            await msg.reply_text("🚨 The pool here is closed - this auction has already started.")
            return
        if auc["player_entry_mode"] == "auto":
            await msg.reply_text("This auction uses AUTO entry. Use the REGISTER button in the pinned pool."); return
        user = update.effective_user
        if user.is_bot:
            await msg.reply_text("Bots cannot register."); return
        conn.execute("INSERT OR IGNORE INTO auction_players(auction_id,user_id,username,player_name,player_set,base_price,status) VALUES(?,?,?,?, 'A', ?, 'available')",
                     (auc["auction_id"], user.id, user.username or "", user.full_name, int(auc["base_price"])))
        changed = conn.execute("SELECT changes()").fetchone()[0]
        conn.commit()
        pool_id = auc["pool_message_id"] if "pool_message_id" in auc.keys() else None
    finally:
        conn.close()
    await msg.reply_text("✅ You are registered." if changed else "You are already registered.")
    await _send_auction_pool(context, update.effective_chat.id, auc["auction_id"], pool_id)


async def auctionset_cmd(update, context):
    """Show the caller or selected player's position in the current auction pool."""
    msg = update.effective_message
    chat = update.effective_chat
    if not chat:
        return
    target_id = None
    target_name = None
    target_username = ""
    if msg.reply_to_message and msg.reply_to_message.from_user:
        target = msg.reply_to_message.from_user
        target_id, target_name, target_username = target.id, target.full_name, target.username or ""
    elif context.args:
        token = context.args[0].strip()
        if token.isdigit():
            target_id = int(token)
        elif token.startswith("@"):
            uname = token[1:].lower()
            conn = _auction_db()
            try:
                row = conn.execute(
                    "SELECT user_id, player_name, username FROM auction_players "
                    "WHERE lower(username)=? ORDER BY rowid DESC LIMIT 1", (uname,)
                ).fetchone()
            finally:
                conn.close()
            if row:
                target_id, target_name, target_username = int(row["user_id"]), row["player_name"], row["username"]
        if target_id is None:
            await msg.reply_text("❌ Player not found. Use a registered @username, user ID, or reply to their message.")
            return
    else:
        target_id = update.effective_user.id
        target_name = update.effective_user.full_name
        target_username = update.effective_user.username or ""

    conn = _auction_db()
    try:
        auc = _active_auction(conn, chat.id)
        if not auc:
            await msg.reply_text("❌ No active auction found in this group.")
            return
        players = conn.execute(
            "SELECT user_id, player_name, username, player_set FROM auction_players "
            "WHERE auction_id=? ORDER BY player_set COLLATE NOCASE, rowid", (auc["auction_id"],)
        ).fetchall()
        total = len(players)
        position = next((i for i, p in enumerate(players, 1) if int(p["user_id"]) == int(target_id)), None)
        player = next((p for p in players if int(p["user_id"]) == int(target_id)), None)
    finally:
        conn.close()
    if not player:
        await msg.reply_text("❌ This player is not in the auction pool.")
        return
    set_name = str(player["player_set"] or "A")
    name = player["player_name"] or target_name or ("@" + player["username"] if player["username"] else str(target_id))
    await msg.reply_text(f"🎟️ {esc(name)} is in Set {esc(set_name)} · #{position} of {total}", parse_mode="HTML")


async def aucset_cmd(update, context):
    if not _auction_admin(update.effective_user.id):
        await update.effective_message.reply_text("🛡️ Owner/Sudo only.")
        return
    if len(context.args) not in (3, 6):
        await update.effective_message.reply_text(
            "Usage: /aucset PURSE SQUAD_LIMIT COUNTDOWN [IMPACT REBAT separate|anyone]"
        ); return
    try:
        purse, squad, timer = map(int, context.args[:3])
        impact, rebat, mode = (1, 1, "separate") if len(context.args) == 3 else (
            int(context.args[3]), int(context.args[4]), context.args[5].lower()
        )
        if purse < 0 or squad < 1 or not 5 <= timer <= 120 or impact < 0 or rebat < 0 or mode not in ("separate", "anyone"):
            raise ValueError
    except ValueError:
        await update.effective_message.reply_text("Invalid values. Timer 5–120 sec; chances cannot be negative; mode separate/anyone.")
        return
    conn = _auction_db()
    try:
        auc = _active_auction(conn, update.effective_chat.id)
        if not auc:
            await update.effective_message.reply_text("Create/select an auction first using /auctionset NAME."); return
        conn.execute("""UPDATE auctions SET purse=?,squad_limit=?,countdown=?,impact_chances=?,rebat_chances=?,chance_mode=? WHERE auction_id=?""",
                     (purse, squad, timer, impact, rebat, mode, auc["auction_id"]))
        conn.execute("UPDATE auction_teams SET purse_left=?,impact_left=?,rebat_left=? WHERE auction_id=?",
                     (purse, impact, rebat, auc["auction_id"]))
        conn.commit()
    finally: conn.close()
    await update.effective_message.reply_text(
        f"✅ Auction settings saved.\nPurse: {purse:,}\nSquad limit: {squad}\nTimer: {timer}s\n"
        f"Impact: {impact} | Rebat: {rebat}\nChance mode: {mode}"
    )


async def auctionsets_cmd(update, context):
    conn = _auction_db()
    try:
        rows = conn.execute("SELECT name,status FROM auctions WHERE chat_id=? ORDER BY auction_id DESC",
                            (update.effective_chat.id,)).fetchall()
    finally: conn.close()
    if not rows:
        await update.effective_message.reply_text("No auctions created in this group."); return
    await update.effective_message.reply_text("🔨 <b>AUCTIONS</b>\n" + "\n".join(
        f"• {esc(r['name'])} — {esc(r['status'])}" for r in rows), parse_mode="HTML")


async def setorder_cmd(update, context):
    if not _auction_admin(update.effective_user.id):
        await update.effective_message.reply_text("Owner/Sudo only."); return
    if not context.args:
        await update.effective_message.reply_text("Usage: /setorder 3 2 4 1"); return
    raw = " ".join(context.args).replace(",", " ")
    order = []
    for token in raw.split():
        if token not in order:
            order.append(token)
    if not order:
        await update.effective_message.reply_text("Provide at least one player set."); return
    conn = _auction_db()
    try:
        auc = _active_auction(conn, update.effective_chat.id)
        if not auc:
            await update.effective_message.reply_text("Create an auction first."); return
        conn.execute("UPDATE auctions SET set_order=? WHERE auction_id=?", (",".join(order), auc["auction_id"]))
        conn.commit()
    finally:
        conn.close()
    await update.effective_message.reply_text("✅ Player set order saved: " + " → ".join(esc(x) for x in order), parse_mode="HTML")


async def addteamlogo_cmd(update, context):
    msg=update.effective_message
    if not msg.reply_to_message or not msg.reply_to_message.photo:
        await msg.reply_text("Reply to a team logo photo with /addteamlogo TEAM_NAME_OR_CODE."); return
    if not context.args:
        await msg.reply_text("Usage: reply to logo photo with /addteamlogo TEAM_NAME_OR_CODE"); return
    team_token=" ".join(context.args).strip()
    conn=_auction_db()
    try:
        auc=_active_auction(conn,update.effective_chat.id)
        if not auc: await msg.reply_text("No active auction."); return
        team=conn.execute("SELECT * FROM auction_teams WHERE auction_id=? AND (lower(team)=lower(?) OR lower(team_code)=lower(?))",(auc["auction_id"],team_token,team_token)).fetchone()
        if not team: await msg.reply_text("Team not found."); return
        if update.effective_user.id not in (team["captain_id"],OWNER_ID) and update.effective_user.id not in SUDOS:
            await msg.reply_text("Only the team captain, Owner or Sudo can set this logo."); return
        fid=msg.reply_to_message.photo[-1].file_id
        conn.execute("UPDATE auction_teams SET logo_file_id=? WHERE auction_id=? AND team=?",(fid,auc["auction_id"],team["team"])); conn.commit()
    finally: conn.close()
    await msg.reply_text(f"✅ Logo saved for {esc(team['team'])}.",parse_mode="HTML")

async def squad_cmd(update, context):
    if not context.args:
        await update.effective_message.reply_text("Usage: /squad TEAM_NAME_OR_CODE"); return
    token=" ".join(context.args).strip()
    conn=_auction_db()
    try:
        # Squad lookup must keep working after bidding ends. Completed auctions
        # retain their team/player records for the tournament; only cancelled
        # auctions are excluded. A newer auction in this group takes precedence.
        auc=conn.execute(
            "SELECT * FROM auctions WHERE chat_id=? AND status!='cancelled' "
            "ORDER BY auction_id DESC LIMIT 1",
            (update.effective_chat.id,)
        ).fetchone()
        if not auc: await update.effective_message.reply_text("No tournament squad data found in this group."); return
        team=conn.execute("SELECT * FROM auction_teams WHERE auction_id=? AND (lower(team)=lower(?) OR lower(team_code)=lower(?))",(auc["auction_id"],token,token)).fetchone()
        if not team: await update.effective_message.reply_text("Team not found."); return
        players=conn.execute("SELECT * FROM auction_players WHERE auction_id=? AND team=? AND status='sold' ORDER BY CASE WHEN user_id=? THEN 0 WHEN user_id=? THEN 1 ELSE 2 END,player_name COLLATE NOCASE",(auc["auction_id"],team["team"],team["captain_id"],team["vc_id"])).fetchall()
        tournament=conn.execute("SELECT name FROM tournaments WHERE status='active' ORDER BY tournament_id DESC LIMIT 1").fetchone()
    finally: conn.close()
    lines=[f"🪪 <b>SQUAD - {esc(team['team'])} ({esc(team['team_code'])})</b>",f"🏆 Tour: {esc(tournament['name']) if tournament else '—'}",f"\n👥 Players: {len(players)}/{auc['squad_limit']}"]
    for i,p in enumerate(players,1):
        suffix=" 🧢" if p["user_id"]==team["captain_id"] else " 🎖️" if p["user_id"]==team["vc_id"] else ""
        lines.append(f"{i:02d}. {mention(p['user_id'],p['player_name'])}{suffix}")
    caption="\n".join(lines)
    if team["logo_file_id"]:
        try: await context.bot.send_photo(update.effective_chat.id,team["logo_file_id"],caption=caption,parse_mode="HTML")
        except Exception: await update.effective_message.reply_text(caption,parse_mode="HTML")
    elif MEDIA.get("AUCTION_SQUAD_MEDIA"):
        await send_media(context.bot,update.effective_chat.id,"AUCTION_SQUAD_MEDIA",caption)
    else:
        await update.effective_message.reply_text(caption,parse_mode="HTML")

async def _set_auction_role(update, context, role, remove=False):
    if not _auction_admin(update.effective_user.id):
        await update.effective_message.reply_text("Owner/Sudo only.")
        return
    msg = update.effective_message
    args = list(context.args)
    reply = msg.reply_to_message if msg else None

    # Removal supports reply, numeric ID, @username, or team code.
    if remove:
        removed_user_ids = []
        if reply and reply.from_user:
            uid, team_code = reply.from_user.id, ""
        elif args and args[0].isdigit():
            uid, team_code = int(args[0]), ""
        elif args and args[0].startswith("@"):
            resolved = await _resolve_user_target(update, context, args)
            if not resolved:
                await msg.reply_text("Username not found in known-user records. Ask them to message the group or reply to their message.")
                return
            uid, team_code = resolved[0], ""
        else:
            uid, team_code = None, (args[0].strip().upper() if args else "")
        conn = _auction_db()
        try:
            auc = _active_auction(conn, update.effective_chat.id)
            if not auc:
                await msg.reply_text("Create an auction first."); return
            col = "captain_id" if role == "cap" else "vc_id"
            if uid is not None:
                rows = conn.execute(f"SELECT team FROM auction_teams WHERE auction_id=? AND {col}=?", (auc["auction_id"], uid)).fetchall()
                removed_user_ids.append(uid)
                conn.execute(f"UPDATE auction_teams SET {col}=NULL WHERE auction_id=? AND {col}=?", (auc["auction_id"], uid))
                # A removed captain becomes available in the pool again; VC remains an ordinary squad member only if separately sold.
                if role == "cap":
                    for row in rows:
                        conn.execute("UPDATE auction_players SET status='available',team='',sold_price=0 WHERE auction_id=? AND user_id=? AND team=? AND status='sold' AND sold_price=0", (auc["auction_id"], uid, row["team"]))
            elif team_code:
                rows = conn.execute(f"SELECT team,{col} AS uid FROM auction_teams WHERE auction_id=? AND upper(team_code)=?", (auc["auction_id"], team_code)).fetchall()
                removed_user_ids.extend(int(row["uid"]) for row in rows if row["uid"])
                conn.execute(f"UPDATE auction_teams SET {col}=NULL WHERE auction_id=? AND upper(team_code)=?", (auc["auction_id"], team_code))
                if role == "cap":
                    for row in rows:
                        if row["uid"]:
                            conn.execute("UPDATE auction_players SET status='available',team='',sold_price=0 WHERE auction_id=? AND user_id=? AND team=? AND status='sold' AND sold_price=0", (auc["auction_id"], row["uid"], row["team"]))
            else:
                await msg.reply_text("Reply to the user, or provide @username, USER_ID, or TEAM_CODE."); return
            # A removed role-holder is no longer an automatic bidder unless they retain the other role.
            for removed_uid in set(removed_user_ids):
                still_role = conn.execute("SELECT 1 FROM auction_teams WHERE auction_id=? AND (captain_id=? OR vc_id=?) LIMIT 1", (auc["auction_id"], removed_uid, removed_uid)).fetchone()
                if not still_role:
                    conn.execute("DELETE FROM auction_bidders WHERE auction_id=? AND user_id=?", (auc["auction_id"], removed_uid))
            conn.commit()
            pool_message_id, auction_id = auc["pool_message_id"], auc["auction_id"]
        finally:
            conn.close()
        await msg.reply_text(f"✅ {role.upper()} removed.")
        await _send_auction_pool(context, update.effective_chat.id, auction_id, pool_message_id)
        return

    target = await _resolve_user_target(update, context, args)
    if not target:
        await msg.reply_text(f"Usage: reply to a user with /addauc{role} ... or /addauc{role} @username ...")
        return
    uid, user_name, username = target
    remaining = args if reply and reply.from_user else args[1:]
    if role == "cap":
        raw = " ".join(remaining).strip()
        if "," not in raw:
            await msg.reply_text("Format: /addauccap @username Team Name, TEAM_CODE (or reply with /addauccap Team Name, TEAM_CODE)")
            return
        team_name, team_code = [x.strip() for x in raw.rsplit(",", 1)]
        team_code = team_code.upper()
        if not team_name or not team_code:
            await msg.reply_text("Team name and team code are required."); return
    else:
        if not remaining:
            await msg.reply_text("Format: /addaucvc @username TEAM_CODE (or reply /addaucvc TEAM_CODE)")
            return
        team_code = remaining[0].strip().upper()
        team_name = None

    conn = _auction_db()
    try:
        auc = _active_auction(conn, update.effective_chat.id)
        if not auc:
            await msg.reply_text("Create an auction first."); return
        if role == "vc":
            team = conn.execute("SELECT team FROM auction_teams WHERE auction_id=? AND upper(team_code)=?", (auc["auction_id"], team_code)).fetchone()
            if not team:
                await msg.reply_text("❌ Team Code not found. Assign the captain first."); return
            team_name = team["team"]
        # Do not allow the same person to be captain/VC of two teams in one auction.
        occupied = conn.execute("SELECT team FROM auction_teams WHERE auction_id=? AND (captain_id=? OR vc_id=?)", (auc["auction_id"], uid, uid)).fetchone()
        if occupied and (role == "cap" or occupied["team"] != team_name):
            await msg.reply_text(f"❌ This user is already assigned to {esc(occupied['team'])}.", parse_mode="HTML"); return
        if role == "cap":
            existing_team = conn.execute("SELECT team FROM auction_teams WHERE auction_id=? AND upper(team_code)=?", (auc["auction_id"], team_code)).fetchone()
            if existing_team and existing_team["team"].lower() != team_name.lower():
                await msg.reply_text("❌ This team code is already used by another team."); return
            conn.execute("INSERT OR IGNORE INTO auction_teams(auction_id,team,team_code,purse_left,impact_left,rebat_left) VALUES(?,?,?,?,?,?)", (auc["auction_id"], team_name, team_code, auc["purse"], auc["impact_chances"], auc["rebat_chances"]))
            conn.execute("UPDATE auction_teams SET captain_id=?,captain_name=?,team_code=? WHERE auction_id=? AND lower(team)=lower(?)", (uid, user_name, team_code, auc["auction_id"], team_name))
            # Captain is a squad member from the start: count them in /squad and keep them out of the auction pool.
            player = conn.execute("SELECT status,team FROM auction_players WHERE auction_id=? AND user_id=?", (auc["auction_id"], uid)).fetchone()
            if player and player["status"] == "sold" and player["team"] and player["team"].lower() != team_name.lower():
                await msg.reply_text("❌ This player is already sold to another team; cannot assign as captain."); return
            conn.execute("INSERT INTO auction_players(auction_id,user_id,username,player_name,player_set,base_price,status,team,sold_price,retained) VALUES(?,?,?,?, 'A', ?, 'sold', ?, 0, 0) ON CONFLICT(auction_id,user_id) DO UPDATE SET username=excluded.username,player_name=excluded.player_name,status='sold',team=excluded.team,sold_price=0", (auc["auction_id"], uid, username, user_name, int(auc["base_price"]), team_name))
        else:
            conn.execute("INSERT OR IGNORE INTO auction_teams(auction_id,team,team_code,purse_left,impact_left,rebat_left) VALUES(?,?,?,?,?,?)", (auc["auction_id"], team_name, team_code, auc["purse"], auc["impact_chances"], auc["rebat_chances"]))
            conn.execute("UPDATE auction_teams SET vc_id=?,vc_name=? WHERE auction_id=? AND upper(team_code)=?", (uid, user_name, auc["auction_id"], team_code))
        # Captains and vice-captains are always approved bidders automatically.
        conn.execute("INSERT OR IGNORE INTO auction_bidders(auction_id,user_id) VALUES(?,?)", (auc["auction_id"], uid))
        conn.commit()
        pool_message_id, auction_id = auc["pool_message_id"], auc["auction_id"]
    finally:
        conn.close()
    await msg.reply_text(f"✅ {role.upper()} <b>{esc(user_name)}</b> saved for <b>{esc(team_name)}</b> ({esc(team_code)})." + ("\n👥 Captain added to squad and removed from player pool." if role == "cap" else ""), parse_mode="HTML")
    await _send_auction_pool(context, update.effective_chat.id, auction_id, pool_message_id)


async def addauccap_cmd(update, context): await _set_auction_role(update, context, "cap")
async def addaucvc_cmd(update, context): await _set_auction_role(update, context, "vc")
async def rmauccap_cmd(update, context): await _set_auction_role(update, context, "cap", True)
async def rmaucvc_cmd(update, context): await _set_auction_role(update, context, "vc", True)


async def _add_auction_player(update, context, retained=False):
    if not _auction_admin(update.effective_user.id):
        await update.effective_message.reply_text("Owner/Sudo only."); return
    msg = update.effective_message
    reply = msg.reply_to_message
    args = list(context.args)
    if reply and reply.from_user:
        uid = reply.from_user.id
        name = reply.from_user.full_name
        username = reply.from_user.username or ""
        player_set = args[0] if args else "A"
    else:
        target = await _resolve_user_target(update, context, args)
        if not target or len(args) < 2:
            await msg.reply_text("Usage: /addauc @username NAME [SET] or /addauc USER_ID NAME [SET] (or reply to player).")
            return
        uid, name, username = target
        player_set = args[2] if len(args) > 2 else "A"
    conn = _auction_db()
    try:
        auc = _active_auction(conn, update.effective_chat.id)
        if not auc:
            await msg.reply_text("Create an auction first."); return
        base = int(auc["base_price"]) if "base_price" in auc.keys() else 100
        conn.execute(
            """INSERT INTO auction_players(auction_id,user_id,username,player_name,player_set,base_price,retained,status)
               VALUES(?,?,?,?,?,?,?,'available')
               ON CONFLICT(auction_id,user_id) DO UPDATE SET username=excluded.username,
               player_name=excluded.player_name,player_set=excluded.player_set,
               base_price=excluded.base_price,retained=excluded.retained,status='available'""",
            (auc["auction_id"], uid, username, name, player_set, base, int(retained))
        )
        conn.commit()
    finally:
        conn.close()
    await msg.reply_text(
        f"✅ {esc(name)} added to set {esc(player_set)} (common base: {base}).",
        parse_mode="HTML"
    )


async def addauc_cmd(update, context): await _add_auction_player(update, context)
async def retain_cmd(update, context): await _add_auction_player(update, context, True)


async def rmretain_cmd(update, context):
    if not _auction_admin(update.effective_user.id): await update.effective_message.reply_text("Owner/Sudo only."); return
    if not context.args or not context.args[0].isdigit(): await update.effective_message.reply_text("Usage: /rmretain USER_ID"); return
    conn = _auction_db()
    try:
        auc = _active_auction(conn, update.effective_chat.id)
        if not auc: await update.effective_message.reply_text("No active auction."); return
        conn.execute("UPDATE auction_players SET retained=0 WHERE auction_id=? AND user_id=?", (auc["auction_id"], int(context.args[0])))
        conn.commit()
    finally: conn.close()
    await update.effective_message.reply_text("✅ Retention removed.")


async def setbaseprice_cmd(update, context):
    if not _auction_admin(update.effective_user.id):
        await update.effective_message.reply_text("Owner/Sudo only."); return
    if len(context.args) != 1:
        await update.effective_message.reply_text("Usage: /setbase 2  (means 2 lakh)"); return
    try:
        lakhs = float(context.args[0])
        price = int(lakhs * 100000)
    except ValueError:
        await update.effective_message.reply_text("Enter a valid base price in lakh, e.g. /setbase 2"); return
    if price < 0:
        await update.effective_message.reply_text("Price cannot be negative."); return
    conn = _auction_db()
    try:
        auc = _active_auction(conn, update.effective_chat.id)
        if not auc:
            await update.effective_message.reply_text("No active auction."); return
        conn.execute("UPDATE auctions SET base_price=? WHERE auction_id=?", (price, auc["auction_id"]))
        conn.execute("UPDATE auction_players SET base_price=? WHERE auction_id=? AND status='available'",
                     (price, auc["auction_id"]))
        conn.commit()
    finally:
        conn.close()
    await update.effective_message.reply_text(f"✅ Common base price set to ₹{price:,} ({lakhs:g} lakh).")


async def setpurse_cmd(update, context):
    if not _auction_admin(update.effective_user.id):
        await update.effective_message.reply_text("Owner/Sudo only.")
        return
    if len(context.args) != 1:
        await update.effective_message.reply_text("Usage: /setpurse 10  (means 10 lakh)")
        return
    try:
        lakhs = float(context.args[0])
        purse = int(lakhs * 100000)
        if not (0 < purse <= 2_000_000_000):
            raise ValueError
    except ValueError:
        await update.effective_message.reply_text("Enter a valid purse in lakh, e.g. /setpurse 10")
        return
    conn = _auction_db()
    try:
        auc = _active_auction(conn, update.effective_chat.id)
        if not auc:
            await update.effective_message.reply_text("No active auction.")
            return
        conn.execute("UPDATE auctions SET purse=? WHERE auction_id=?", (purse, auc["auction_id"]))
        # Reset each team's available purse to the newly configured auction purse.
        conn.execute("UPDATE auction_teams SET purse_left=? WHERE auction_id=?", (purse, auc["auction_id"]))
        conn.commit()
        auction_id = auc["auction_id"]
        pool_message_id = auc["pool_message_id"]
    finally:
        conn.close()
    await update.effective_message.reply_text(f"✅ Auction purse set to {_auction_money(purse)}.")
    await _send_auction_pool(context, update.effective_chat.id, auction_id, pool_message_id)


async def changepurse_cmd(update, context):
    # Same lakh-based behaviour as /setpurse; both commands set the auction purse.
    await setpurse_cmd(update, context)


async def addbidder_cmd(update, context):
    if not _auction_admin(update.effective_user.id): await update.effective_message.reply_text("Owner/Sudo only."); return
    reply = update.effective_message.reply_to_message
    if reply and reply.from_user: uid = reply.from_user.id
    elif context.args and context.args[0].isdigit(): uid = int(context.args[0])
    else: await update.effective_message.reply_text("Reply to a player or use /addbidder USER_ID."); return
    conn = _auction_db()
    try:
        auc = _active_auction(conn, update.effective_chat.id)
        if not auc: await update.effective_message.reply_text("No active auction."); return
        conn.execute("INSERT OR IGNORE INTO auction_bidders(auction_id,user_id) VALUES(?,?)", (auc["auction_id"], uid))
        conn.commit()
    finally: conn.close()
    await update.effective_message.reply_text(f"✅ Bidder {uid} added.")


async def endauction_cmd(update, context):
    uid = update.effective_user.id
    conn = _auction_db()
    try:
        auc = _active_auction(conn, update.effective_chat.id)
        if not auc:
            await update.effective_message.reply_text("No active auction."); return
        creator = int(auc["created_by"])
        if uid != creator and uid != OWNER_ID:
            await update.effective_message.reply_text(
                "🛡️ Only the auction creator or bot Owner can end this auction."
            )
            return
        teams = conn.execute("SELECT COUNT(*) FROM auction_teams WHERE auction_id=?", (auc["auction_id"],)).fetchone()[0]
    finally:
        conn.close()
    keyboard = InlineKeyboardMarkup([[
        InlineKeyboardButton("✅ CONFIRM END", callback_data=f"auctionend:confirm:{auc['auction_id']}:{update.effective_chat.id}"),
        InlineKeyboardButton("❌ CANCEL", callback_data=f"auctionend:cancel:{auc['auction_id']}:{update.effective_chat.id}")
    ]])
    await update.effective_message.reply_text(
        "⚠️ <b>END AUCTION CONFIRMATION</b>\n\n"
        "Are you sure you want to end this auction?\n\n"
        f"🏏 Auction: <b>{esc(auc['name'])}</b>\n"
        f"👥 Teams: <b>{teams}</b>\n"
        f"🔨 Status: <b>{esc(auc['status'].title())}</b>\n\n"
        "This action will close the auction.",
        parse_mode="HTML", reply_markup=keyboard
    )


async def endauction_callback(update, context):
    q = update.callback_query
    try:
        _, action, auction_id_text, chat_id_text = q.data.split(":", 3)
        auction_id, chat_id = int(auction_id_text), int(chat_id_text)
    except Exception:
        await q.answer("Invalid confirmation.", show_alert=True); return
    if q.message.chat_id != chat_id:
        await q.answer("This confirmation belongs to another group.", show_alert=True); return
    conn = _auction_db()
    try:
        auc = conn.execute("SELECT * FROM auctions WHERE auction_id=? AND chat_id=?", (auction_id, chat_id)).fetchone()
        if not auc or auc["status"] in ("completed", "cancelled"):
            await q.answer("This auction is no longer active.", show_alert=True); return
        if q.from_user.id not in (int(auc["created_by"]), OWNER_ID):
            await q.answer("Only the auction creator or bot Owner can confirm.", show_alert=True); return
        if action == "cancel":
            await q.answer("Auction continues.")
            await q.edit_message_text("↩️ <b>Auction continues. End-auction cancelled.</b>", parse_mode="HTML")
            return
        if action != "confirm":
            await q.answer("Invalid action.", show_alert=True); return
        conn.execute("UPDATE auctions SET status='completed' WHERE auction_id=?", (auction_id,))
        conn.commit()
        pool_id = auc["pool_message_id"] if "pool_message_id" in auc.keys() else None
    finally:
        conn.close()
    for job in context.job_queue.jobs():
        if job.name == f"auction-pool-{auction_id}":
            job.schedule_removal()
    if pool_id:
        try:
            await context.bot.delete_message(chat_id=chat_id, message_id=pool_id)
        except Exception:
            pass
    await q.answer("Auction ended.")
    await q.edit_message_text(f"🏁 Auction <b>{esc(auc['name'])}</b> ended.", parse_mode="HTML")


async def endtournament_cmd(update, context):
    if not _tour_admin(update.effective_user.id):
        await update.effective_message.reply_text("Owner/Sudo only.")
        return
    conn = _auction_db()
    try:
        tour = _active_tournament(conn)
        if not tour:
            await update.effective_message.reply_text("No active tournament to end.")
            return
        auction_id = tour["auction_id"] if "auction_id" in tour.keys() else None
        team_count = conn.execute("SELECT COUNT(*) FROM tournament_teams WHERE tournament_id=?", (tour["tournament_id"],)).fetchone()[0]
        fixture_count = conn.execute("SELECT COUNT(*) FROM tournament_fixtures WHERE tournament_id=?", (tour["tournament_id"],)).fetchone()[0]
    finally:
        conn.close()
    kb = InlineKeyboardMarkup([[
        InlineKeyboardButton("🗑 CONFIRM END TOURNAMENT", callback_data=f"endtournament:confirm:{tour['tournament_id']}:{update.effective_chat.id}"),
        InlineKeyboardButton("❌ CANCEL", callback_data=f"endtournament:cancel:{tour['tournament_id']}:{update.effective_chat.id}")
    ]])
    await update.effective_message.reply_text(
        "⚠️ <b>END TOURNAMENT CONFIRMATION</b>\n\n"
        f"🏆 Tournament: <b>{esc(tour['name'])}</b>\n👥 Teams: {team_count} · 📊 Fixtures: {fixture_count}\n\n"
        "This permanently clears this tournament's teams, fixtures, tournament stats, venues and linked auction data. Global career stats and wallets will remain safe.\n\nContinue?",
        parse_mode="HTML", reply_markup=kb)


async def endtournament_callback(update, context):
    q = update.callback_query
    try:
        _, action, tid_text, chat_text = q.data.split(":", 3)
        tid, chat_id = int(tid_text), int(chat_text)
    except Exception:
        await q.answer("Invalid confirmation.", show_alert=True); return
    if q.message.chat_id != chat_id:
        await q.answer("This confirmation belongs to another group.", show_alert=True); return
    if not _tour_admin(q.from_user.id):
        await q.answer("Owner/Sudo only.", show_alert=True); return
    conn = _auction_db()
    try:
        tour = conn.execute("SELECT * FROM tournaments WHERE tournament_id=? AND status='active'", (tid,)).fetchone()
        if not tour:
            await q.answer("This tournament is no longer active.", show_alert=True); return
        if action == "cancel":
            await q.answer("Cancelled.")
            await q.edit_message_text("↩️ <b>Tournament data was kept. Nothing was deleted.</b>", parse_mode="HTML")
            return
        if action != "confirm":
            await q.answer("Invalid action.", show_alert=True); return
        fixtures = conn.execute("SELECT fixture_id,venue_chat_id FROM tournament_fixtures WHERE tournament_id=?", (tid,)).fetchall()
        auction_id = tour["auction_id"] if "auction_id" in tour.keys() else None
        # Archive tournament-specific records; retain history for past-tournament views.
        conn.execute("UPDATE tournaments SET status='ended' WHERE tournament_id=?", (tid,))
        if auction_id is not None:
            conn.execute(
                "UPDATE auctions SET status='completed',current_player_id=NULL,current_bid=0,"
                "current_bidder='',current_bidder_id=NULL WHERE auction_id=?",
                (auction_id,)
            )
        conn.commit()
    finally:
        conn.close()
    # Stop all jobs and in-memory match sessions tied to this tournament/auction.
    fixture_ids = {int(r["fixture_id"]) for r in fixtures}
    venue_ids = {int(r["venue_chat_id"]) for r in fixtures}
    for job in context.job_queue.jobs():
        name = job.name or ""
        if auction_id is not None and name == f"auction-pool-{auction_id}":
            job.schedule_removal()
        if any(name == f"tour-ready-{fid}" or name.startswith(f"tour-fixture-{fid}") for fid in fixture_ids):
            job.schedule_removal()
    for chat in venue_ids:
        tm = TEAM_MATCHES.get(chat)
        if tm and str(getattr(tm, "code", "")).startswith("tour-"):
            cancel_match_jobs(context, chat)
            TEAM_MATCHES.pop(chat, None)
    await q.answer("Tournament ended; history archived.")
    await q.edit_message_text(
        f"🏁 <b>{esc(tour['name'])}</b> tournament ended.\n\n"
        "📚 Tournament and auction history archived safely.\n"
        "🌍 Global career stats and wallets remain unchanged.",
        parse_mode="HTML"
    )


async def startauc_cmd(update, context):
    if not _auction_admin(update.effective_user.id): await update.effective_message.reply_text("Owner/Sudo only."); return
    conn = _auction_db()
    try:
        auc = _active_auction(conn, update.effective_chat.id)
        if not auc: await update.effective_message.reply_text("Create an auction first using /auctionset NAME."); return
        teams = conn.execute("SELECT COUNT(*) FROM auction_teams WHERE auction_id=?", (auc["auction_id"],)).fetchone()[0]
        players = conn.execute("SELECT COUNT(*) FROM auction_players WHERE auction_id=? AND status='available' AND retained=0", (auc["auction_id"],)).fetchone()[0]
        if teams < 2 or players < 1:
            await update.effective_message.reply_text("Add at least 2 teams and 1 available player before starting."); return
        conn.execute("UPDATE auctions SET status='live' WHERE auction_id=?", (auc["auction_id"],))
        conn.commit()
        team_rows = conn.execute("SELECT team,captain_id,captain_name,vc_name,purse_left FROM auction_teams WHERE auction_id=?", (auc["auction_id"],)).fetchall()
    finally: conn.close()
    captain_lines = []
    for index, team in enumerate(team_rows, 1):
        captain = mention(team["captain_id"], team["captain_name"] or "Captain") if team["captain_id"] else esc(team["captain_name"] or "Captain not assigned")
        captain_lines.append(
            f"{index}. 👑 {captain} — <b>{esc(team['team'])}</b>\n"
            f"   💰 Remaining Purse: {team['purse_left']:,}"
        )
    cap_count = sum(1 for team in team_rows if team["captain_id"])
    kb = InlineKeyboardMarkup([[InlineKeyboardButton("🔨 START BIDDING", callback_data="auction:next")]])
    lobby_msg = await update.effective_message.reply_text(
        f"🔨 <b>SPIDEY AUCTION LOBBY</b>\n\n"
        f"🏆 Tournament: {esc(auc['name'])}\n"
        f"👥 Teams: {int(auc['team_slots'] or 0)} · Players: {players}\n\n"
        f"━━━━━━━━━━━━━━━━━━\n"
        f"🧢 <b>CAPTAINS · {cap_count}/{int(auc['team_slots'] or 0)}</b>\n\n" +
        ("\n\n".join(captain_lines) if captain_lines else "No captains added yet.") +
        f"\n\n━━━━━━━━━━━━━━━━━━\n"
        f"👥 Available Players: {players}\n"
        f"👇 Auctioneer can start bidding.",
        parse_mode="HTML", reply_markup=kb
    )
    conn = _auction_db()
    try:
        conn.execute("UPDATE auctions SET current_message_id=? WHERE auction_id=?",
                     (lobby_msg.message_id, auc["auction_id"]))
        conn.commit()
    finally:
        conn.close()
    conn = _auction_db()
    try:
        conn.execute("UPDATE auctions SET current_message_id=? WHERE auction_id=?",
                     (lobby_msg.message_id, auc["auction_id"]))
        conn.commit()
    finally:
        conn.close()
    conn = _auction_db()
    try:
        conn.execute("UPDATE auctions SET current_message_id=? WHERE auction_id=?",
                     (lobby_msg.message_id, auc["auction_id"]))
        conn.commit()
    finally:
        conn.close()
    try:
        await context.bot.pin_chat_message(update.effective_chat.id, lobby_msg.message_id, disable_notification=True)
    except Exception:
        log.exception("Could not pin auction lobby")
    await _close_auction_pool(context, update.effective_chat.id, auc["auction_id"])


async def _auction_next_player(chat_id, context, unsold=False):
    conn = _auction_db()
    try:
        auc = _active_auction(conn, chat_id)
        if not auc or auc["status"] != "live": return "Auction is not live."
        configured_order = [x.strip() for x in str(auc["set_order"] or "A").split(",") if x.strip()]
        if configured_order:
            cases = " ".join([f"WHEN '{x.replace(chr(39), chr(39)*2)}' THEN {i}" for i, x in enumerate(configured_order)])
            order_sql = f"CASE player_set {cases} ELSE {len(configured_order)} END, user_id"
        else:
            order_sql = "player_set,user_id"
        unsold = bool(unsold or int(auc["unsold_round"] or 0))
        state = "unsold" if unsold else "available"
        player = conn.execute(f"SELECT * FROM auction_players WHERE auction_id=? AND status=? AND (?=1 OR retained=0) ORDER BY {order_sql} LIMIT 1",
            (auc["auction_id"], state, int(unsold))).fetchone()
        if not player:
            conn.execute("UPDATE auctions SET status='completed',current_player_id=NULL,unsold_round=0 WHERE auction_id=?", (auc["auction_id"],))
            conn.commit()
            return "🏁 <b>AUCTION COMPLETED</b> — no players remain."
        conn.execute("UPDATE auction_players SET status='bidding' WHERE auction_id=? AND user_id=?", (auc["auction_id"], player["user_id"]))
        conn.execute("UPDATE auctions SET current_player_id=?,current_bid=?,current_bidder='',current_bidder_id=NULL,status='live' WHERE auction_id=?",
                     (player["user_id"], player["base_price"], auc["auction_id"]))
        conn.commit()
        stats_conn = _stats_db()
        try:
            career = stats_conn.execute(
                "SELECT matches_played,runs,wickets,runs_conceded,balls_bowled FROM career_stats WHERE user_id=?",
                (player["user_id"],)
            ).fetchone()
        finally:
            stats_conn.close()
        matches = int(career["matches_played"]) if career else 0
        runs = int(career["runs"]) if career else 0
        wickets = int(career["wickets"]) if career else 0
        economy = (int(career["runs_conceded"]) * 6 / int(career["balls_bowled"])) if career and career["balls_bowled"] else None
        economy_text = f"{economy:.2f}" if economy is not None else "—"
        remaining_players = conn.execute(
            "SELECT COUNT(*) FROM auction_players WHERE auction_id=? AND status='available' AND retained=0",
            (auc["auction_id"],)
        ).fetchone()[0]
        lot_number = conn.execute(
            "SELECT COUNT(*) FROM auction_players WHERE auction_id=? AND status IN ('sold','unsold')",
            (auc["auction_id"],)
        ).fetchone()[0] + 1
        player_caption = (
            f"🏏 <b>PLAYER ON THE BLOCK</b>\n\n"
            f"👤 {mention(player['user_id'], player['player_name'])}\n"
            f"└ Set {esc(player['player_set'])} · Lot {lot_number}\n\n"
            f"🎽 Matches: {matches}  •  Runs: {runs}\n"
            f"🎯 Wickets: {wickets}  •  Eco: {economy_text}\n\n"
            f"━━━━━━━━━━━━━━━━━━\n"
            f"💰 <b>BASE PRICE · {_auction_money(player['base_price'])}</b>\n\n"
            f"🔨 Bid using <code>/bid AMOUNT</code>\n"
            f"👥 {remaining_players} player(s) remaining"
        )
        player_message = None
        try:
            photos = await context.bot.get_user_profile_photos(player["user_id"], limit=1)
            if photos and photos.photos:
                profile_file_id = photos.photos[0][-1].file_id
                player_message = await context.bot.send_photo(
                    chat_id, profile_file_id, caption=player_caption, parse_mode="HTML"
                )
        except Exception:
            log.exception("Could not fetch auction player profile photo for user %s", player["user_id"])
        if player_message is None:
            player_message = await send_media(context.bot, chat_id, "AUCTION_BID_MEDIA", player_caption)
        # Individual player cards are deliberately not pinned. Only Set announcements are pinned.
        _auction_schedule_timer(context, chat_id, auc["auction_id"], player["user_id"], 20)
        return None
    finally: conn.close()


async def auction_countdown_job(context):
    data = context.job.data
    conn = _auction_db()
    try:
        auc = conn.execute("SELECT * FROM auctions WHERE auction_id=?", (data["auction_id"],)).fetchone()
        if (not auc or auc["status"] != "live" or auc["current_player_id"] != data["player_id"]
                or int(auc["timer_token"] or 0) != int(data.get("token", -1))):
            return
        has_bid = bool(auc["current_bidder"])
    finally:
        conn.close()
    result = await _auction_finalize(data["chat_id"], context, has_bid)
    await send_media(context.bot, data["chat_id"], "AUCTION_SOLD_MEDIA", result)
    await asyncio.sleep(2)
    next_message = await _auction_next_player(data["chat_id"], context)
    if next_message:
        await context.bot.send_message(data["chat_id"], next_message, parse_mode="HTML")


async def auction_callback(update, context):
    q = update.callback_query
    if not _auction_admin(q.from_user.id): await q.answer("Auctioneer/Owner/Sudo only.", show_alert=True); return
    await q.answer()
    msg = await _auction_next_player(q.message.chat_id, context)
    if msg: await q.message.reply_text(msg, parse_mode="HTML")


async def bid_cmd(update, context):
    if len(context.args) != 1:
        await update.effective_message.reply_text("❌ Send a valid bid in Lakh, within the auction purse limit. Example: /bid 100 for 1 Cr.")
        return
    try:
        lakhs = float(context.args[0])
        if lakhs <= 0:
            raise ValueError
        amount = int(round(lakhs * 100000))
    except ValueError:
        await update.effective_message.reply_text("❌ Send a valid bid in Lakh, within the auction purse limit. Example: /bid 100 for 1 Cr.")
        return
    conn = _auction_db()
    try:
        auc = _active_auction(conn, update.effective_chat.id)
        if not auc or auc["status"] != "live" or not auc["current_player_id"]:
            await update.effective_message.reply_text("No player is currently open for bidding.")
            return
        allowed = conn.execute("SELECT 1 FROM auction_bidders WHERE auction_id=? AND user_id=?",
                               (auc["auction_id"], update.effective_user.id)).fetchone()
        if not allowed and not _auction_admin(update.effective_user.id):
            await update.effective_message.reply_text("You are not an approved bidder.")
            return
        team = conn.execute("SELECT * FROM auction_teams WHERE auction_id=? AND (captain_id=? OR vc_id=?)",
                            (auc["auction_id"], update.effective_user.id, update.effective_user.id)).fetchone()
        if not team:
            await update.effective_message.reply_text("Your team is not assigned. Ask staff to assign your captain/vice-captain role.")
            return
        if ((auc["current_bidder"] and amount <= auc["current_bid"]) or
                (not auc["current_bidder"] and amount < auc["current_bid"])):
            await update.effective_message.reply_text(
                f"❌ First bid must be at least {_auction_money(auc['current_bid'])}."
                if not auc["current_bidder"] else
                f"❌ Bid must be higher than {_auction_money(auc['current_bid'])}."
            )
            return
        if amount > team["purse_left"]:
            await update.effective_message.reply_text("Team purse is insufficient.")
            return
        squad = conn.execute("SELECT COUNT(*) FROM auction_players WHERE auction_id=? AND team=? AND status='sold'",
                             (auc["auction_id"], team["team"])).fetchone()[0]
        if squad >= auc["squad_limit"]:
            await update.effective_message.reply_text("Squad limit reached.")
            return
        is_opening = not bool(auc["current_bidder"])
        conn.execute("UPDATE auctions SET current_bid=?,current_bidder=?,current_bidder_id=? WHERE auction_id=?",
                     (amount, team["team"], update.effective_user.id, auc["auction_id"]))
        player = conn.execute("SELECT * FROM auction_players WHERE auction_id=? AND user_id=?",
                              (auc["auction_id"], auc["current_player_id"])).fetchone()
        remaining_purse = team["purse_left"] - amount
        projected_squad_size = squad + 1
        conn.commit()
        heading = "💰 <b>OPENING BID</b>" if is_opening else "🔨 <b>NEW BID</b>"
        bid_caption = (
            f"{heading}\n\n"
            f"👤 {mention(player['user_id'], player['player_name'])}\n"
            "━━━━━━━━━━━━━━━━━━\n"
            f"🆕 {'FIRST BID' if is_opening else 'NEW BID'} · {_auction_money(amount)}\n"
            f"👑 Bidder · {mention(update.effective_user.id, update.effective_user.full_name)}\n\n"
            f"🏷️ Team · {esc(team['team'])} [{esc(team['team_code'])}]\n"
            f"💼 Purse · {_auction_money(remaining_purse)} · 👥 Squad {projected_squad_size}/{auc['squad_limit']}\n\n"
            f"⏳ 20s LEFT"
        )
        timer_seconds = 20
        auction_id = auc["auction_id"]
        player_id = auc["current_player_id"]
    finally:
        conn.close()
    # Invalidate the previous timer immediately after the valid bid is committed,
    # before any Telegram media/network await can let the old timer fire.
    _auction_schedule_timer(context, update.effective_chat.id, auction_id, player_id, timer_seconds)
    await send_media(context.bot, update.effective_chat.id, "AUCTION_BID_MEDIA", bid_caption)


async def _auction_finalize(chat_id, context, sold=True):
    conn = _auction_db()
    try:
        auc = _active_auction(conn, chat_id)
        if not auc or not auc["current_player_id"]: return "No player is open."
        player = conn.execute("SELECT * FROM auction_players WHERE auction_id=? AND user_id=?",
                              (auc["auction_id"], auc["current_player_id"])).fetchone()
        if sold and auc["current_bidder"]:
            team = conn.execute("SELECT * FROM auction_teams WHERE auction_id=? AND lower(team)=lower(?)",
                                (auc["auction_id"], auc["current_bidder"])).fetchone()
            if not team or team["purse_left"] < auc["current_bid"]:
                sold = False
            else:
                conn.execute("UPDATE auction_teams SET purse_left=purse_left-? WHERE auction_id=? AND team=?",
                             (auc["current_bid"], auc["auction_id"], team["team"]))
                conn.execute("UPDATE auction_players SET status='sold',team=?,sold_price=? WHERE auction_id=? AND user_id=?",
                             (team["team"], auc["current_bid"], auc["auction_id"], player["user_id"]))
        if not sold:
            conn.execute("UPDATE auction_players SET status='unsold',team='',sold_price=0 WHERE auction_id=? AND user_id=?",
                         (auc["auction_id"], player["user_id"]))
        sold_team_name = auc["current_bidder"]
        sold_price = auc["current_bid"]
        team_mention = esc(sold_team_name)
        remaining_purse = 0
        squad_size = 0
        if sold:
            sold_team_row = conn.execute(
                "SELECT * FROM auction_teams WHERE auction_id=? AND lower(team)=lower(?)",
                (auc["auction_id"], sold_team_name)
            ).fetchone()
            if sold_team_row:
                team_mention = (mention(sold_team_row["captain_id"], sold_team_name)
                                if sold_team_row["captain_id"] else f"<b>{esc(sold_team_name)}</b>")
                remaining_purse = sold_team_row["purse_left"]
                squad_size = conn.execute(
                    "SELECT COUNT(*) FROM auction_players WHERE auction_id=? AND team=? AND status='sold'",
                    (auc["auction_id"], sold_team_name)
                ).fetchone()[0]
        conn.execute("UPDATE auctions SET current_player_id=NULL,current_bid=0,current_bidder='',current_bidder_id=NULL WHERE auction_id=?",
                     (auc["auction_id"],))
        conn.commit()
        if sold:
            is_captain = bool(sold_team_row and sold_team_row["captain_id"] == auc["current_bidder_id"])
            is_vc = bool(sold_team_row and sold_team_row["vc_id"] == auc["current_bidder_id"])
            bidder_name = (sold_team_row["captain_name"] if is_captain else
                           sold_team_row["vc_name"] if is_vc else sold_team_name) if sold_team_row else sold_team_name
            bidder_label = " (Captain)" if is_captain else " (Vice-Captain)" if is_vc else ""
            team_code = sold_team_row["team_code"] if sold_team_row else ""
            bidder_mention = mention(auc["current_bidder_id"], bidder_name) if auc["current_bidder_id"] else esc(bidder_name)
            return (
                "✅ <b>PLAYER SOLD!</b>\n\n"
                f"👤 {mention(player['user_id'], player['player_name'])}\n\n"
                f"🏷️ Base: {_auction_money(player['base_price'])} → 💰 {_auction_money(sold_price)}\n"
                f"🔨 Won by: {bidder_mention}{bidder_label}\n"
                f"🪧 {esc(sold_team_name)} [{esc(team_code)}]\n"
                f"💼 {_auction_money(remaining_purse)} left · Squad {squad_size}/{auc['squad_limit']}"
            )
        return f"❌ <b>PLAYER UNSOLD</b>\n\n👤 {mention(player['user_id'], player['player_name'])}\n\nNo team placed a successful bid."
    finally: conn.close()


async def _auction_target_id(update, context):
    msg = update.effective_message
    if msg.reply_to_message and msg.reply_to_message.from_user:
        u = msg.reply_to_message.from_user
        return u.id, u.full_name, u.username or ""
    if context.args:
        token = context.args[0].strip()
        if token.isdigit():
            return int(token), None, ""
        if token.startswith("@"):
            resolved = await _resolve_user_target(update, context, list(context.args))
            if resolved:
                return resolved[0], resolved[1], resolved[2]
    u = update.effective_user
    return u.id, u.full_name, u.username or ""


async def rmauc_cmd(update, context):
    if not _auction_admin(update.effective_user.id):
        await update.effective_message.reply_text("Owner/Sudo only."); return
    target = await _auction_target_id(update, context)
    if not target:
        await update.effective_message.reply_text("Reply to a player or use /rmauc @username / USER_ID."); return
    uid, fallback_name, _ = target
    conn = _auction_db()
    try:
        auc = _active_auction(conn, update.effective_chat.id)
        if not auc:
            await update.effective_message.reply_text("No active auction."); return
        row = conn.execute("SELECT * FROM auction_players WHERE auction_id=? AND user_id=?", (auc["auction_id"], uid)).fetchone()
        if not row:
            await update.effective_message.reply_text("Player is not in this auction pool."); return
        if row["status"] == "sold":
            await update.effective_message.reply_text("Sold players cannot be removed with /rmauc. Use /rmsold."); return
        player_name = row["player_name"] or fallback_name or str(uid)
        conn.execute("DELETE FROM auction_players WHERE auction_id=? AND user_id=?", (auc["auction_id"], uid))
        conn.commit()
        pool_id = auc["pool_message_id"]
        auction_id = auc["auction_id"]
    finally:
        conn.close()
    await update.effective_message.reply_text(
        f"🚪 Removed from the auction pool\n   • {esc(player_name)}\n\n"
        "They will not be re-added automatically. While the lobby is open they can rejoin with /register or the Enter as Player button, or staff can use /addauc.",
        parse_mode="HTML")
    await _send_auction_pool(context, update.effective_chat.id, auction_id, pool_id)


async def mycard_cmd(update, context):
    uid, fallback_name, _ = await _auction_target_id(update, context)
    conn = _auction_db()
    try:
        auc = conn.execute(
            "SELECT * FROM auctions WHERE chat_id=? AND status!='cancelled' "
            "ORDER BY auction_id DESC LIMIT 1",
            (update.effective_chat.id,)
        ).fetchone()
        if not auc:
            await update.effective_message.reply_text("No saved auction card found.")
            return
        player = conn.execute(
            "SELECT * FROM auction_players WHERE auction_id=? AND user_id=?",
            (auc["auction_id"], uid)
        ).fetchone()
    finally:
        conn.close()

    if not player:
        await update.effective_message.reply_text("No saved auction card found for this player.")
        return

    stats_conn = _stats_db()
    try:
        career = stats_conn.execute(
            "SELECT matches_played,runs,wickets,runs_conceded,balls_bowled "
            "FROM career_stats WHERE user_id=?",
            (uid,)
        ).fetchone()
    finally:
        stats_conn.close()

    matches = int(career["matches_played"]) if career else 0
    runs = int(career["runs"]) if career else 0
    wickets = int(career["wickets"]) if career else 0
    economy = (
        int(career["runs_conceded"]) * 6 / int(career["balls_bowled"])
        if career and int(career["balls_bowled"] or 0) else None
    )
    economy_text = f"{economy:.2f}" if economy is not None else "—"
    player_name = player["player_name"] or fallback_name or "Anonymous"
    base_text = _auction_money(player["base_price"]).replace("₹", "", 1)
    player_tag = mention(uid, player_name)
    caption = (
        "🪞 <b>AUCTION CARD PREVIEW</b>\n"
        f"  👤 {player_tag}\n"
        "🎟 Auction position not assigned\n\n"
        f"🎽 Matches: {matches}  •  Runs: {runs}\n"
        f"🎯 Wickets: {wickets}  •  Eco: {economy_text}\n\n"
        f"💵 BASE · {esc(base_text)}\n"
        "Preview only · not a live bidding card"
    )

    # Prefer the player's current Telegram profile photo; fall back to the
    # globally configured POTM default image if Telegram has no accessible PFP.
    profile_bytes = None
    try:
        photos = await context.bot.get_user_profile_photos(uid, limit=1)
        if photos and photos.total_count and photos.photos and photos.photos[0]:
            photo_file = await context.bot.get_file(photos.photos[0][-1].file_id)
            profile_bytes = bytes(await photo_file.download_as_bytearray())
    except Exception:
        log.exception("Could not fetch auction preview player's Telegram profile photo")

    reply_to_id = update.effective_message.message_id
    if profile_bytes:
        try:
            photo_stream = io.BytesIO(profile_bytes)
            photo_stream.name = "auction_card_preview.jpg"
            await context.bot.send_photo(
                chat_id=update.effective_chat.id,
                photo=photo_stream,
                caption=caption,
                parse_mode="HTML",
                reply_to_message_id=reply_to_id
            )
            return
        except Exception:
            log.exception("Could not send auction preview player's profile photo; trying POTM default")

    fallback = MEDIA.get("potm_default")
    if isinstance(fallback, list):
        fallback = fallback[-1] if fallback else None
    if isinstance(fallback, dict):
        fallback = fallback.get("file_id")
    if fallback:
        try:
            await context.bot.send_photo(
                chat_id=update.effective_chat.id,
                photo=fallback,
                caption=caption,
                parse_mode="HTML",
                reply_to_message_id=reply_to_id
            )
            return
        except Exception:
            log.exception("Could not send POTM default image for auction card preview")

    await update.effective_message.reply_text(caption, parse_mode="HTML")


def _mysquad_tournament_rows(conn, chat_id, uid):
    return conn.execute(
        """SELECT DISTINCT t.tournament_id,t.name AS tournament_name,a.auction_id
           FROM tournaments t
           JOIN auctions a ON a.auction_id=t.auction_id
           JOIN auction_teams tm ON tm.auction_id=a.auction_id
           LEFT JOIN auction_players ap
             ON ap.auction_id=a.auction_id AND ap.team=tm.team
                AND ap.user_id=? AND ap.status='sold'
           WHERE a.chat_id=?
             AND t.status='active'
             AND (tm.captain_id=? OR tm.vc_id=? OR ap.user_id IS NOT NULL)
           ORDER BY t.tournament_id DESC""",
        (uid, chat_id, uid, uid)
    ).fetchall()


async def _send_mysquad_for_auction(bot, chat_id, uid, auction_id, reply_to=None):
    conn = _auction_db()
    try:
        auc = conn.execute(
            "SELECT a.*,t.name AS tournament_name FROM auctions a "
            "LEFT JOIN tournaments t ON t.auction_id=a.auction_id "
            "WHERE a.auction_id=? AND a.chat_id=? AND t.status='active'",
            (auction_id, chat_id)
        ).fetchone()
        if not auc:
            await bot.send_message(chat_id, "This tournament has ended. Its squad is archived and no longer active.", reply_to_message_id=reply_to)
            return
        team = conn.execute(
            """SELECT DISTINCT tm.* FROM auction_teams tm
               LEFT JOIN auction_players ap
                 ON ap.auction_id=tm.auction_id AND ap.team=tm.team
                    AND ap.user_id=? AND ap.status='sold'
               WHERE tm.auction_id=?
                 AND (tm.captain_id=? OR tm.vc_id=? OR ap.user_id IS NOT NULL)
               LIMIT 1""",
            (uid, auction_id, uid, uid)
        ).fetchone()
        if not team:
            await bot.send_message(chat_id, "You did not participate in this tournament's squad.", reply_to_message_id=reply_to)
            return
        players = conn.execute(
            """SELECT * FROM auction_players
               WHERE auction_id=? AND team=? AND status='sold'
               ORDER BY CASE WHEN user_id=? THEN 0 WHEN user_id=? THEN 1 ELSE 2 END,
                        player_name COLLATE NOCASE""",
            (auction_id, team["team"], team["captain_id"], team["vc_id"])
        ).fetchall()
        squad_limit = int(auc["squad_limit"])
        tournament_name = auc["tournament_name"] or auc["name"]
    finally:
        conn.close()

    cap = mention(team["captain_id"], team["captain_name"] or "Captain") if team["captain_id"] else "—"
    vc = mention(team["vc_id"], team["vc_name"] or "Vice-Captain") if team["vc_id"] else "—"
    lines = [
        "👥 <b>MY SQUAD</b>",
        f"\n🏟️ Tournament: {esc(tournament_name)}",
        f"🏏 Team: {esc(team['team'])} [{esc(team['team_code'])}]",
        f"🧢 Captain: {cap}",
        f"🎖️ Vice-captain: {vc}",
        f"\n👥 Players: {len(players)}/{squad_limit}"
    ]
    for i, player in enumerate(players, 1):
        suffix = " 🧢" if player["user_id"] == team["captain_id"] else " 🎖️" if player["user_id"] == team["vc_id"] else ""
        you = " · You" if player["user_id"] == uid else ""
        lines.append(f"{i}. {mention(player['user_id'], player['player_name'])}{suffix}{you}")
    lines.append("\nTournament roster — saved purchases and squad roles.")
    await bot.send_message(chat_id, "\n".join(lines), parse_mode="HTML", reply_to_message_id=reply_to)


async def mysquad_cmd(update, context):
    uid = update.effective_user.id
    chat_id = update.effective_chat.id
    conn = _auction_db()
    try:
        tournaments = _mysquad_tournament_rows(conn, chat_id, uid)
    finally:
        conn.close()
    if not tournaments:
        await update.effective_message.reply_text("You are not assigned to a squad in any tournament.")
        return
    if len(tournaments) == 1:
        await _send_mysquad_for_auction(
            context.bot, chat_id, uid, int(tournaments[0]["auction_id"]),
            reply_to=update.effective_message.message_id
        )
        return
    rows = []
    for tournament in tournaments:
        label = str(tournament["tournament_name"] or "Tournament")[:50]
        rows.append([InlineKeyboardButton(
            label, callback_data=f"mysquadview:{uid}:{int(tournament['auction_id'])}"
        )])
    await update.effective_message.reply_text(
        "👥 <b>MY TOURNAMENT SQUADS</b>\nChoose a tournament to view its squad:",
        parse_mode="HTML", reply_markup=InlineKeyboardMarkup(rows)
    )


async def mysquadview_callback(update, context):
    q = update.callback_query
    try:
        _, owner_text, auction_text = q.data.split(":", 2)
        owner_id, auction_id = int(owner_text), int(auction_text)
    except (TypeError, ValueError):
        await q.answer("Invalid tournament selection.", show_alert=True)
        return
    if q.from_user.id != owner_id:
        await q.answer("This squad menu belongs to another user.", show_alert=True)
        return
    await q.answer()
    await _send_mysquad_for_auction(
        context.bot, q.message.chat_id, owner_id, auction_id,
        reply_to=q.message.message_id
    )


async def purse_cmd(update, context):
    conn = _auction_db()
    try:
        auc = _active_auction(conn, update.effective_chat.id)
        if not auc:
            await update.effective_message.reply_text("No active auction."); return
        allowed = _auction_admin(update.effective_user.id) or conn.execute("SELECT 1 FROM auction_teams WHERE auction_id=? AND (captain_id=? OR vc_id=?)", (auc["auction_id"], update.effective_user.id, update.effective_user.id)).fetchone()
        if not allowed:
            await update.effective_message.reply_text("Only Owner, Sudo, Team Captain or Vice-Captain can view purse standings."); return
        teams = conn.execute("SELECT * FROM auction_teams WHERE auction_id=? ORDER BY purse_left DESC, team COLLATE NOCASE", (auc["auction_id"],)).fetchall()
        lines = ["💼 <b>PURSE STANDINGS</b>", f"  {esc(auc['name'])} · Start {_auction_money(auc['purse'])}"]
        total_left = total_used = 0
        for i, t in enumerate(teams, 1):
            sold = conn.execute("SELECT COUNT(*) FROM auction_players WHERE auction_id=? AND team=? AND status='sold'", (auc["auction_id"], t["team"])).fetchone()[0]
            locked = conn.execute("SELECT COUNT(*) FROM auction_players WHERE auction_id=? AND team=? AND status='sold' AND retained=1", (auc["auction_id"], t["team"])).fetchone()[0]
            bought = max(0, sold - locked)
            used = int(auc["purse"]) - int(t["purse_left"])
            total_left += int(t["purse_left"]); total_used += used
            lines.append(f"\n{i}. <b>{esc(t['team'])} [{esc(t['team_code'])}]</b>\n     Squad {sold}/{auc['squad_limit']} · 🔒 {locked} · 🔨 {bought}\n     Used {_auction_money(used)} · Left {_auction_money(t['purse_left'])}")
        lines.append(f"\n📊 <b>TOTAL</b>\n     Left · {_auction_money(total_left)}\n     Used · {_auction_money(total_used)}")
    finally:
        conn.close()
    await update.effective_message.reply_text("\n".join(lines), parse_mode="HTML")


async def rmsold_cmd(update, context):
    if not _auction_admin(update.effective_user.id):
        await update.effective_message.reply_text("Owner/Sudo only."); return
    target = await _auction_target_id(update, context)
    uid = target[0]
    conn = _auction_db()
    try:
        auc = _active_auction(conn, update.effective_chat.id)
        if not auc:
            await update.effective_message.reply_text("No active auction."); return
        p = conn.execute("SELECT * FROM auction_players WHERE auction_id=? AND user_id=? AND status='sold'", (auc["auction_id"], uid)).fetchone()
        if not p:
            await update.effective_message.reply_text("This player is not currently sold."); return
        team = conn.execute("SELECT * FROM auction_teams WHERE auction_id=? AND team=?", (auc["auction_id"], p["team"])).fetchone()
        if not team:
            await update.effective_message.reply_text("Purchasing team record not found."); return
        refund = int(p["sold_price"] or 0)
        conn.execute("UPDATE auction_teams SET purse_left=purse_left+? WHERE auction_id=? AND team=?", (refund, auc["auction_id"], team["team"]))
        conn.execute("UPDATE auction_players SET status='unsold',team='',sold_price=0 WHERE auction_id=? AND user_id=?", (auc["auction_id"], uid))
        purse_now = int(team["purse_left"]) + refund
        squad_now = conn.execute("SELECT COUNT(*) FROM auction_players WHERE auction_id=? AND team=? AND status='sold'", (auc["auction_id"], team["team"])).fetchone()[0]
        conn.commit()
    finally:
        conn.close()
    await update.effective_message.reply_text(
        f"🧹 <b>SOLD PLAYER REMOVED</b>\n\n🏏 {mention(uid, p['player_name'])}\n⬅️ Pulled from {esc(team['team'])} [{esc(team['team_code'])}]\n"
        f"💰 Refunded: {_auction_money(refund)}\n💼 Purse now: {_auction_money(purse_now)}\n📋 Squad now: {squad_now}/{auc['squad_limit']}\n\n"
        "The player is in the unsold pool and the auction keeps running.", parse_mode="HTML")


async def pause_cmd(update, context):
    if not _auction_admin(update.effective_user.id):
        await update.effective_message.reply_text("Owner/Sudo only."); return
    conn = _auction_db()
    try:
        auc = _active_auction(conn, update.effective_chat.id)
        if not auc or auc["status"] != "live":
            await update.effective_message.reply_text("No live auction to pause."); return
        remaining = int(auc["countdown"] or 20)
        timer_names = {
            f"auction-{auc['auction_id']}-{auc['current_player_id']}",
            f"auction-{auc['auction_id']}-{auc['current_player_id']}-once",
            f"auction-{auc['auction_id']}-{auc['current_player_id']}-twice",
        }
        jobs = [j for j in context.job_queue.jobs() if j.name in timer_names]
        end_job = next((j for j in jobs if j.name == f"auction-{auc['auction_id']}-{auc['current_player_id']}"), None)
        if end_job:
            try:
                remaining = max(1, int(end_job.next_t.timestamp() - time.time()))
            except Exception:
                remaining = int(auc["countdown"] or 20)
        for job in jobs:
            job.schedule_removal()
        conn.execute("UPDATE auctions SET status='paused',remaining_seconds=?,paused_at=? WHERE auction_id=?",
                     (remaining, time.time(), auc["auction_id"]))
        conn.commit()
    finally:
        conn.close()
    await update.effective_message.reply_text(f"⏸ Auction paused. Remaining time: {remaining}s.")


async def resume_cmd(update, context):
    if not _auction_admin(update.effective_user.id):
        await update.effective_message.reply_text("Owner/Sudo only."); return
    conn = _auction_db()
    try:
        auc = _active_auction(conn, update.effective_chat.id)
        if not auc or auc["status"] != "paused":
            await update.effective_message.reply_text("Auction is not paused."); return
        remaining = max(1, int(auc["remaining_seconds"] or auc["countdown"] or 20))
        conn.execute("UPDATE auctions SET status='live',remaining_seconds=NULL,paused_at=NULL WHERE auction_id=?", (auc["auction_id"],))
        conn.commit()
        if auc["current_player_id"]:
            _auction_schedule_timer(context, update.effective_chat.id, auc["auction_id"],
                                    auc["current_player_id"], remaining)
    finally:
        conn.close()
    await update.effective_message.reply_text(f"▶️ Auction resumed with {remaining}s remaining.")


async def skipplayer_cmd(update, context):
    if not _auction_admin(update.effective_user.id):
        await update.effective_message.reply_text("Owner/Sudo only."); return
    text = await _auction_finalize(update.effective_chat.id, context, False)
    await update.effective_message.reply_text(text, parse_mode="HTML")
    await asyncio.sleep(1)
    next_message = await _auction_next_player(update.effective_chat.id, context)
    if next_message:
        await update.effective_message.reply_text(next_message, parse_mode="HTML")


async def startunsoldround_cmd(update, context):
    if not _auction_admin(update.effective_user.id):
        await update.effective_message.reply_text("Owner/Sudo only.")
        return

    chat_id = update.effective_chat.id
    conn = _auction_db()
    try:
        # The main round marks the auction "completed" when no available
        # players remain. Fetch the latest auction regardless of that status,
        # otherwise /startunsoldround cannot find it.
        auc = conn.execute(
            "SELECT * FROM auctions WHERE chat_id=? AND status!='cancelled' "
            "ORDER BY auction_id DESC LIMIT 1",
            (chat_id,)
        ).fetchone()
        if not auc:
            await update.effective_message.reply_text("No auction found in this group.")
            return

        if auc["current_player_id"]:
            await update.effective_message.reply_text(
                "A player is already open for bidding. Finish or skip that player first."
            )
            return

        unsold_count = conn.execute(
            "SELECT COUNT(*) FROM auction_players WHERE auction_id=? AND status='unsold'",
            (auc["auction_id"],)
        ).fetchone()[0]
        if not unsold_count:
            await update.effective_message.reply_text("No unsold players available for the second round.")
            return

        conn.execute(
            "UPDATE auctions SET status='live',current_player_id=NULL,current_bid=0,"
            "current_bidder='',current_bidder_id=NULL,unsold_round=1 WHERE auction_id=?",
            (auc["auction_id"],)
        )
        conn.commit()
    finally:
        conn.close()

    text = await _auction_next_player(chat_id, context, unsold=True)
    if text:
        await update.effective_message.reply_text(text, parse_mode="HTML")


async def addplayer_cmd(update, context):
    if not _auction_admin(update.effective_user.id):
        await update.effective_message.reply_text("Owner/Sudo only.")
        return
    msg = update.effective_message
    args = list(context.args)
    reply = msg.reply_to_message if msg else None
    if not args:
        await msg.reply_text("Usage: reply + /addplayer TEAM_CODE, or /addplayer TEAM_CODE @username / USER_ID")
        return
    team_code = args[0].strip().upper()
    if reply and reply.from_user:
        target = (reply.from_user.id, reply.from_user.full_name, reply.from_user.username or "")
    else:
        target = await _resolve_user_target(update, context, args[1:])
    if not target:
        await msg.reply_text("Player not found. Use a reply, numeric Telegram ID, or known @username.")
        return
    uid, name, username = target
    conn = _auction_db()
    try:
        auc = _active_auction(conn, update.effective_chat.id)
        if not auc:
            await msg.reply_text("No active auction.")
            return
        team = conn.execute("SELECT * FROM auction_teams WHERE auction_id=? AND (upper(team_code)=? OR lower(team)=lower(?))", (auc["auction_id"], team_code, team_code)).fetchone()
        if not team:
            await msg.reply_text("Unknown team code.")
            return
        existing = conn.execute("SELECT status,team FROM auction_players WHERE auction_id=? AND user_id=?", (auc["auction_id"], uid)).fetchone()
        if existing and existing["status"] == "sold" and existing["team"] and existing["team"].lower() != team["team"].lower():
            await msg.reply_text(f"Player already belongs to {esc(existing['team'])}.", parse_mode="HTML")
            return
        count = conn.execute("SELECT COUNT(*) FROM auction_players WHERE auction_id=? AND team=? AND status='sold'", (auc["auction_id"], team["team"])).fetchone()[0]
        if not existing or existing["status"] != "sold":
            if count >= auc["squad_limit"]:
                await msg.reply_text("Squad limit reached.")
                return
        conn.execute("INSERT INTO auction_players(auction_id,user_id,username,player_name,player_set,base_price,status,team,sold_price,retained) VALUES(?,?,?,?, 'A', ?, 'sold', ?, 0, 0) ON CONFLICT(auction_id,user_id) DO UPDATE SET username=excluded.username,player_name=excluded.player_name,status='sold',team=excluded.team,sold_price=0,retained=0",
                     (auc["auction_id"], uid, username, name, int(auc["base_price"]), team["team"]))
        conn.commit()
        pool_id, auction_id = auc["pool_message_id"], auc["auction_id"]
    finally:
        conn.close()
    await msg.reply_text(f"✅ {esc(name)} added directly to {esc(team['team'])} ({esc(team_code)}).\n💰 Price: ₹0", parse_mode="HTML")
    await _send_auction_pool(context, update.effective_chat.id, auction_id, pool_id)


async def rmplayer_cmd(update, context):
    if not _auction_admin(update.effective_user.id):
        await update.effective_message.reply_text("Owner/Sudo only.")
        return
    msg = update.effective_message
    args = list(context.args)
    reply = msg.reply_to_message if msg else None
    if not args:
        await msg.reply_text("Usage: reply + /rmplayer TEAM_CODE, or /rmplayer TEAM_CODE @username / USER_ID")
        return
    team_code = args[0].strip().upper()
    if reply and reply.from_user:
        target = (reply.from_user.id, reply.from_user.full_name, reply.from_user.username or "")
    else:
        target = await _resolve_user_target(update, context, args[1:])
    if not target:
        await msg.reply_text("Player not found. Use a reply, numeric Telegram ID, or known @username.")
        return
    uid, _, _ = target
    conn = _auction_db()
    try:
        auc = _active_auction(conn, update.effective_chat.id)
        if not auc:
            await msg.reply_text("No active auction.")
            return
        team = conn.execute("SELECT * FROM auction_teams WHERE auction_id=? AND (upper(team_code)=? OR lower(team)=lower(?))", (auc["auction_id"], team_code, team_code)).fetchone()
        if not team:
            await msg.reply_text("Unknown team code.")
            return
        player = conn.execute("SELECT * FROM auction_players WHERE auction_id=? AND user_id=? AND team=? AND status='sold'", (auc["auction_id"], uid, team["team"])).fetchone()
        if not player:
            await msg.reply_text("This player is not in that team's squad.")
            return
        conn.execute("UPDATE auction_players SET status='available',team='',sold_price=0,retained=0 WHERE auction_id=? AND user_id=?", (auc["auction_id"], uid))
        conn.execute("UPDATE auction_teams SET captain_id=CASE WHEN captain_id=? THEN NULL ELSE captain_id END,captain_name=CASE WHEN captain_id=? THEN NULL ELSE captain_name END,vc_id=CASE WHEN vc_id=? THEN NULL ELSE vc_id END,vc_name=CASE WHEN vc_id=? THEN NULL ELSE vc_name END WHERE auction_id=? AND team=?", (uid, uid, uid, uid, auc["auction_id"], team["team"]))
        conn.commit()
        pool_id, auction_id = auc["pool_message_id"], auc["auction_id"]
    finally:
        conn.close()
    await msg.reply_text(f"✅ {esc(player['player_name'])} removed from {esc(team['team'])} and returned to the auction pool.", parse_mode="HTML")
    await _send_auction_pool(context, update.effective_chat.id, auction_id, pool_id)

async def change_auction_role_cmd(update, context, role):
    if not _auction_admin(update.effective_user.id): await update.effective_message.reply_text("Owner/Sudo only."); return
    if len(context.args) < 2: await update.effective_message.reply_text("Usage: /changeauccap TEAM USER_ID"); return
    team = context.args[0]
    try: uid = int(context.args[1])
    except ValueError: await update.effective_message.reply_text("User ID must be numeric."); return
    conn = _auction_db()
    try:
        auc = _active_auction(conn, update.effective_chat.id)
        if not auc: await update.effective_message.reply_text("No active auction."); return
        col = "captain_id" if role == "cap" else "vc_id"
        namecol = "captain_name" if role == "cap" else "vc_name"
        conn.execute(f"UPDATE auction_teams SET {col}=?,{namecol}=? WHERE auction_id=? AND lower(team)=lower(?)",
                     (uid, str(uid), auc["auction_id"], team))
        conn.commit()
    finally: conn.close()
    await update.effective_message.reply_text("✅ Team role changed.")


async def changeauccap_cmd(update, context): await change_auction_role_cmd(update, context, "cap")
async def changeaucvcap_cmd(update, context): await change_auction_role_cmd(update, context, "vc")


async def trade_cmd(update, context):
    if len(context.args) != 3:
        await update.effective_message.reply_text("Usage: /trade FROM_TEAM TO_TEAM USER_ID"); return
    from_team, to_team, uid_s = context.args
    try: uid = int(uid_s)
    except ValueError: await update.effective_message.reply_text("USER_ID must be numeric."); return
    conn = _auction_db()
    try:
        auc = _active_auction(conn, update.effective_chat.id)
        if not auc: await update.effective_message.reply_text("No active auction."); return
        player = conn.execute("SELECT * FROM auction_players WHERE auction_id=? AND user_id=? AND status='sold' AND lower(team)=lower(?)",
                              (auc["auction_id"], uid, from_team)).fetchone()
        f = conn.execute("SELECT * FROM auction_teams WHERE auction_id=? AND lower(team)=lower(?)", (auc["auction_id"], from_team)).fetchone()
        t = conn.execute("SELECT * FROM auction_teams WHERE auction_id=? AND lower(team)=lower(?)", (auc["auction_id"], to_team)).fetchone()
        if not player or not f or not t: await update.effective_message.reply_text("Invalid player/team for trade."); return
        cur = conn.execute("INSERT INTO auction_trades(auction_id,from_team,to_team,player_id) VALUES(?,?,?,?)",
                           (auc["auction_id"], f["team"], t["team"], uid))
        trade_id = cur.lastrowid
        conn.commit()
    finally: conn.close()
    kb = InlineKeyboardMarkup([[InlineKeyboardButton("✅ Approve", callback_data=f"auctrade:{trade_id}:yes"),
                                InlineKeyboardButton("❌ Reject", callback_data=f"auctrade:{trade_id}:no")]])
    await update.effective_message.reply_text(
        f"🔁 Trade #{trade_id}: player <code>{uid}</code> from <b>{esc(from_team)}</b> to <b>{esc(to_team)}</b>.\n"
        "One Captain or VC from EACH team must approve.", parse_mode="HTML", reply_markup=kb)


async def auction_trade_callback(update, context):
    q = update.callback_query
    try: _, tid_s, choice = q.data.split(":")
    except ValueError: await q.answer("Invalid trade."); return
    conn = _auction_db()
    try:
        trade = conn.execute("SELECT * FROM auction_trades WHERE trade_id=?", (int(tid_s),)).fetchone()
        if not trade or trade["status"] != "pending": await q.answer("Trade is no longer pending.", show_alert=True); return
        auc = conn.execute("SELECT * FROM auctions WHERE auction_id=?", (trade["auction_id"],)).fetchone()
        team = _auction_team_for_user(conn, auc["auction_id"], q.from_user.id)
        if not team or team["team"] not in (trade["from_team"], trade["to_team"]):
            await q.answer("Only a Captain/VC of either involved team can approve.", show_alert=True); return
        if choice == "no":
            conn.execute("UPDATE auction_trades SET status='rejected' WHERE trade_id=?", (trade["trade_id"],))
            conn.commit()
            await q.answer("Trade rejected.")
            await q.edit_message_text(f"❌ Trade #{tid_s} rejected.")
            return
        col = "from_approved" if team["team"] == trade["from_team"] else "to_approved"
        conn.execute(f"UPDATE auction_trades SET {col}=1 WHERE trade_id=?", (trade["trade_id"],))
        fresh = conn.execute("SELECT * FROM auction_trades WHERE trade_id=?", (trade["trade_id"],)).fetchone()
        if fresh["from_approved"] and fresh["to_approved"]:
            conn.execute("UPDATE auction_players SET team=? WHERE auction_id=? AND user_id=?",
                         (trade["to_team"], trade["auction_id"], trade["player_id"]))
            conn.execute("UPDATE auction_trades SET status='approved' WHERE trade_id=?", (trade["trade_id"],))
        conn.commit()
        done = fresh["from_approved"] and fresh["to_approved"]
    finally: conn.close()
    await q.answer("Approval recorded.")
    if done: await q.edit_message_text(f"✅ Trade #{tid_s} approved by both teams and completed.")
    else: await q.answer("Waiting for the other team's Captain/VC approval.")


async def auction_command_callback(update, context):
    q = update.callback_query
    if q.data == "auction:setup":
        await auction_setup_menu(update, context)
        return
    if q.data == "auction:next":
        if not _auction_admin(q.from_user.id): await q.answer("Auctioneer/Owner/Sudo only.", show_alert=True); return
        await q.answer()
        text = await _auction_next_player(q.message.chat_id, context)
        if text: await q.message.reply_text(text, parse_mode="HTML")
    else:
        await q.answer()



async def error_handler(update, context):
    log.exception("Unhandled Telegram update error", exc_info=context.error)


async def _set_all_known_coins(update, context):
    if update.effective_user.id != OWNER_ID:
        await update.effective_message.reply_text("🛡️ Owner only."); return
    if len(context.args) != 1 or not context.args[0].isdigit():
        await update.effective_message.reply_text("Usage: /setcoins AMOUNT or /resetcoins AMOUNT"); return
    amount = int(context.args[0])
    conn = _stats_db()
    try:
        known = {int(r[0]) for r in conn.execute("SELECT user_id FROM career_stats")}
        known.update(int(r[0]) for r in conn.execute("SELECT user_id FROM user_wallets"))
        # Include users previously seen in private chats by the bot registry.
        try:
            registry = _registry_conn()
            reg = registry.execute("SELECT chat_id FROM recipients WHERE kind='user' AND active=1").fetchall()
            known.update(int(r[0]) for r in reg)
            registry.close()
        except sqlite3.Error:
            pass
        conn.executemany("INSERT INTO user_wallets(user_id,coins) VALUES(?,?) ON CONFLICT(user_id) DO UPDATE SET coins=excluded.coins,updated_at=CURRENT_TIMESTAMP",
                         [(uid, amount) for uid in known])
        conn.commit()
    finally:
        conn.close()
    await update.effective_message.reply_text(f"✅ Coins set to {amount} for {len(known)} known/registered users.")

async def setcoins_cmd(update, context):
    await _set_all_known_coins(update, context)

async def resetcoins_cmd(update, context):
    await _set_all_known_coins(update, context)



# ---------------- TOURNAMENT / FIXTURE SYSTEM ----------------
def _active_tournament(conn):
    return conn.execute("SELECT * FROM tournaments WHERE status='active' ORDER BY tournament_id DESC LIMIT 1").fetchone()

def _tour_admin(uid):
    return uid == OWNER_ID or uid in SUDOS

def _tour_fixture(chat_id, statuses=("scheduled", "ready", "live")):
    conn = _stats_db()
    try:
        marks = ",".join("?" for _ in statuses)
        return conn.execute(f"SELECT f.*,t.name AS tournament_name FROM tournament_fixtures f JOIN tournaments t USING(tournament_id) WHERE f.venue_chat_id=? AND t.status='active' AND f.status IN ({marks}) ORDER BY f.scheduled_at LIMIT 1", (chat_id,*statuses)).fetchone()
    finally: conn.close()

async def setplaying_cmd(update, context):
    if not _tour_admin(update.effective_user.id):
        await update.effective_message.reply_text("Owner/Sudo only."); return
    if len(context.args) != 1 or not context.args[0].isdigit():
        await update.effective_message.reply_text("Usage: /setplaying NUMBER\nExample: /setplaying 8"); return
    size = int(context.args[0])
    if not 1 <= size <= 30:
        await update.effective_message.reply_text("Playing size must be between 1 and 30."); return
    conn = _stats_db()
    try:
        t = _active_tournament(conn)
        if not t:
            await update.effective_message.reply_text("Create an auction with /setupauction first."); return
        conn.execute("UPDATE tournaments SET playing_size=? WHERE tournament_id=?", (size, t["tournament_id"]))
        # Clear pending XI submissions so captains must submit the newly configured size.
        conn.execute("UPDATE tournament_fixtures SET xi1='[]',xi2='[]' WHERE tournament_id=? AND status IN ('scheduled','ready')", (t["tournament_id"],))
        conn.commit()
        name = t["name"]
    finally:
        conn.close()
    await update.effective_message.reply_text(f"🧢 <b>Playing size updated!</b>\n🏆 {esc(name)}\n👥 Each team must select exactly <b>{size}</b> players.", parse_mode="HTML")

async def setvenue_cmd(update, context):
    if not _tour_admin(update.effective_user.id): await update.effective_message.reply_text("Owner/Sudo only."); return
    ids=[]
    for x in context.args:
        try: ids.append(int(x))
        except ValueError: pass
    if not ids and update.effective_chat.type in (ChatType.GROUP,ChatType.SUPERGROUP): ids=[update.effective_chat.id]
    if not ids: await update.effective_message.reply_text("Usage: /setvenue CHAT_ID [CHAT_ID ...] (or run in a venue group)"); return
    conn=_stats_db()
    try:
        t=_active_tournament(conn)
        if not t: await update.effective_message.reply_text("Create an auction with /setupauction first."); return
        conn.execute("DELETE FROM tournament_venues WHERE tournament_id=?",(t["tournament_id"],))
        conn.executemany("INSERT OR IGNORE INTO tournament_venues(tournament_id,chat_id) VALUES(?,?)",[(t["tournament_id"],x) for x in ids]); conn.commit()
    finally: conn.close()
    await update.effective_message.reply_text("📍 Tournament venues saved:\n"+"\n".join(f"• <code>{x}</code>" for x in ids),parse_mode="HTML")

async def addvenue_cmd(update, context):
    if not _tour_admin(update.effective_user.id): await update.effective_message.reply_text("Owner/Sudo only."); return
    try: cid=int(context.args[0]) if context.args else update.effective_chat.id
    except ValueError: await update.effective_message.reply_text("Usage: /addvenue CHAT_ID"); return
    conn=_stats_db()
    try:
        t=_active_tournament(conn)
        if not t: await update.effective_message.reply_text("No active tournament."); return
        conn.execute("INSERT OR IGNORE INTO tournament_venues VALUES(?,?)",(t["tournament_id"],cid)); conn.commit()
    finally: conn.close()
    await update.effective_message.reply_text(f"✅ Venue added: <code>{cid}</code>",parse_mode="HTML")

async def removevenue_cmd(update, context):
    if not _tour_admin(update.effective_user.id): await update.effective_message.reply_text("Owner/Sudo only."); return
    try: cid=int(context.args[0]) if context.args else update.effective_chat.id
    except ValueError: await update.effective_message.reply_text("Usage: /removevenue CHAT_ID"); return
    conn=_stats_db()
    try:
        t=_active_tournament(conn)
        if not t: await update.effective_message.reply_text("No active tournament."); return
        conn.execute("DELETE FROM tournament_venues WHERE tournament_id=? AND chat_id=?",(t["tournament_id"],cid)); conn.commit()
    finally: conn.close()
    await update.effective_message.reply_text(f"🗑 Venue removed: <code>{cid}</code>",parse_mode="HTML")

async def listvenues_cmd(update, context):
    conn=_stats_db()
    try:
        t=_active_tournament(conn)
        rows=conn.execute("SELECT chat_id FROM tournament_venues WHERE tournament_id=?",(t["tournament_id"],)).fetchall() if t else []
    finally: conn.close()
    await update.effective_message.reply_text("📍 <b>TOURNAMENT VENUES</b>\n"+("\n".join(f"• <code>{r[0]}</code>" for r in rows) if rows else "No venues configured."),parse_mode="HTML")

async def setcaptain_cmd(update, context):
    if not _tour_admin(update.effective_user.id): await update.effective_message.reply_text("Owner/Sudo only."); return
    if len(context.args)<2 or not context.args[-1].lstrip("@").isdigit():
        await update.effective_message.reply_text("Usage: /setcaptain TEAM_NAME USER_ID"); return
    team=" ".join(context.args[:-1]); uid=int(context.args[-1])
    conn=_stats_db()
    try:
        t=_active_tournament(conn)
        if not t: await update.effective_message.reply_text("No active tournament."); return
        conn.execute("INSERT INTO tournament_teams(tournament_id,team_name,captain_id) VALUES(?,?,?) ON CONFLICT(tournament_id,team_name) DO UPDATE SET captain_id=excluded.captain_id",(t["tournament_id"],team,uid)); conn.commit()
    finally: conn.close()
    await update.effective_message.reply_text(f"🧢 Captain saved for {esc(team)}: {mention(uid,str(uid))}",parse_mode="HTML")

async def setvicecaptain_cmd(update, context):
    if not _tour_admin(update.effective_user.id): await update.effective_message.reply_text("Owner/Sudo only."); return
    if len(context.args)<2 or not context.args[-1].isdigit():
        await update.effective_message.reply_text("Usage: /setvicecaptain TEAM_NAME USER_ID"); return
    team=" ".join(context.args[:-1]); uid=int(context.args[-1]); conn=_stats_db()
    try:
        t=_active_tournament(conn)
        if not t: await update.effective_message.reply_text("No active tournament."); return
        conn.execute("INSERT INTO tournament_teams(tournament_id,team_name,vice_captain_id) VALUES(?,?,?) ON CONFLICT(tournament_id,team_name) DO UPDATE SET vice_captain_id=excluded.vice_captain_id",(t["tournament_id"],team,uid)); conn.commit()
    finally: conn.close()
    await update.effective_message.reply_text(f"🎖️ Vice-captain saved for {esc(team)}: {mention(uid,str(uid))}",parse_mode="HTML")

def _parse_fixture_line(line):
    parts=[x.strip() for x in line.split("|")]
    if len(parts)!=3 or not all(parts):
        raise ValueError("Use: TEAM A | TEAM B | YYYY-MM-DD HH:MM")
    from datetime import datetime
    dt=datetime.strptime(parts[2],"%Y-%m-%d %H:%M").replace(tzinfo=ZoneInfo("Asia/Kolkata"))
    if parts[0].casefold()==parts[1].casefold():
        raise ValueError("Both teams cannot be the same.")
    return parts[0],parts[1],dt

async def addfixture_cmd(update, context):
    if not _tour_admin(update.effective_user.id):
        await update.effective_message.reply_text("Owner/Sudo only."); return
    raw=" ".join(context.args); parts=[x.strip() for x in raw.split("|")]
    try:
        if len(parts)!=3: raise ValueError
        team1,team2,dt=_parse_fixture_line(raw)
    except ValueError:
        await update.effective_message.reply_text("Usage: /addfixture TEAM A | TEAM B | YYYY-MM-DD HH:MM"); return
    conn=_stats_db()
    try:
        t=_active_tournament(conn)
        if not t: await update.effective_message.reply_text("Create a tournament first."); return
        venues=[r[0] for r in conn.execute("SELECT chat_id FROM tournament_venues WHERE tournament_id=? ORDER BY chat_id",(t["tournament_id"],))]
        if not venues: await update.effective_message.reply_text("Set venue groups first with /setvenue."); return
        count=conn.execute("SELECT COUNT(*) FROM tournament_fixtures WHERE tournament_id=?",(t["tournament_id"],)).fetchone()[0]
        venue=venues[count%len(venues)]
        cur=conn.execute("INSERT INTO tournament_fixtures(tournament_id,team1,team2,scheduled_at,venue_chat_id) VALUES(?,?,?,?,?)",(t["tournament_id"],team1,team2,dt.isoformat(),venue)); fid=cur.lastrowid; conn.commit()
    finally: conn.close()
    await update.effective_message.reply_text(f"📅 Fixture #{fid} saved: <b>{esc(team1)} vs {esc(team2)}</b>\n🕒 {dt:%Y-%m-%d %H:%M} IST\n📍 Venue: <code>{venue}</code>",parse_mode="HTML")

async def addfixtures_cmd(update, context):
    if not _tour_admin(update.effective_user.id):
        await update.effective_message.reply_text("Owner/Sudo only."); return
    msg=update.effective_message.text or ""
    lines=[x.strip() for x in msg.splitlines()[1:] if x.strip()]
    if not lines:
        await update.effective_message.reply_text("Format:\n/addfixtures\nTEAM A | TEAM B | YYYY-MM-DD HH:MM\nTEAM C | TEAM D | YYYY-MM-DD HH:MM"); return
    parsed=[]; errors=[]
    for n,line in enumerate(lines,1):
        try: parsed.append(_parse_fixture_line(line))
        except ValueError as e: errors.append(f"Line {n}: {esc(str(e))}")
    if errors:
        await update.effective_message.reply_text("❌ No fixtures added. Please fix these lines:\n"+"\n".join(errors),parse_mode="HTML"); return
    conn=_stats_db()
    try:
        t=_active_tournament(conn)
        if not t: await update.effective_message.reply_text("Create a tournament first."); return
        venues=[r[0] for r in conn.execute("SELECT chat_id FROM tournament_venues WHERE tournament_id=? ORDER BY chat_id",(t["tournament_id"],))]
        if not venues: await update.effective_message.reply_text("Set venue groups first with /setvenue."); return
        count=conn.execute("SELECT COUNT(*) FROM tournament_fixtures WHERE tournament_id=?",(t["tournament_id"],)).fetchone()[0]
        added=[]
        for i,(team1,team2,dt) in enumerate(parsed):
            venue=venues[(count+i)%len(venues)]
            cur=conn.execute("INSERT INTO tournament_fixtures(tournament_id,team1,team2,scheduled_at,venue_chat_id) VALUES(?,?,?,?,?)",(t["tournament_id"],team1,team2,dt.isoformat(),venue))
            added.append((cur.lastrowid,team1,team2,dt,venue))
        conn.commit()
    finally: conn.close()
    out=[f"✅ <b>{len(added)} fixtures added</b>"]
    for fid,a,b,dt,venue in added:
        out.append(f"\n#{fid} · <b>{esc(a)} vs {esc(b)}</b>\n🕒 {dt:%Y-%m-%d %H:%M} IST · 📍 <code>{venue}</code>")
    await update.effective_message.reply_text("\n".join(out),parse_mode="HTML")

async def editfixture_cmd(update, context):
    if not _tour_admin(update.effective_user.id):
        await update.effective_message.reply_text("Owner/Sudo only."); return
    raw=" ".join(context.args); parts=[x.strip() for x in raw.split("|")]
    if len(parts) not in (4,5) or not parts[0].isdigit():
        await update.effective_message.reply_text("Usage: /editfixture ID | TEAM A | TEAM B | YYYY-MM-DD HH:MM | [VENUE_CHAT_ID]"); return
    try:
        team1,team2,dt=_parse_fixture_line(" | ".join(parts[1:4]))
        venue=int(parts[4]) if len(parts)==5 else None
    except ValueError:
        await update.effective_message.reply_text("Invalid details. Date format: YYYY-MM-DD HH:MM; optional venue must be a chat ID."); return
    conn=_stats_db()
    try:
        t=_active_tournament(conn)
        if not t: await update.effective_message.reply_text("No active tournament."); return
        fixture=conn.execute("SELECT * FROM tournament_fixtures WHERE fixture_id=? AND tournament_id=?",(int(parts[0]),t["tournament_id"])).fetchone()
        if not fixture: await update.effective_message.reply_text("Fixture ID not found in the active tournament. Use /fixtures."); return
        if fixture["status"] in ("live","completed"):
            await update.effective_message.reply_text("Live/completed fixtures cannot be edited."); return
        if venue is not None:
            allowed=conn.execute("SELECT 1 FROM tournament_venues WHERE tournament_id=? AND chat_id=?",(t["tournament_id"],venue)).fetchone()
            if not allowed: await update.effective_message.reply_text("That venue is not configured. Add it with /addvenue first."); return
        else: venue=fixture["venue_chat_id"]
        conn.execute("UPDATE tournament_fixtures SET team1=?,team2=?,scheduled_at=?,venue_chat_id=?,ready1=0,ready2=0,reminder30=0,reminder5=0,started_notice=0,status='scheduled',toss_winner=NULL,toss_choice=NULL,xi1='[]',xi2='[]' WHERE fixture_id=?",(team1,team2,dt.isoformat(),venue,int(parts[0])))
        conn.commit()
    finally: conn.close()
    await update.effective_message.reply_text(f"✏️ <b>Fixture #{parts[0]} updated</b>\n⚔️ {esc(team1)} vs {esc(team2)}\n🕒 {dt:%Y-%m-%d %H:%M} IST\n📍 <code>{venue}</code>",parse_mode="HTML")

async def fixtures_cmd(update, context):
    conn=_stats_db()
    try:
        t=_active_tournament(conn)
        rows=conn.execute("SELECT * FROM tournament_fixtures WHERE tournament_id=? ORDER BY scheduled_at",(t["tournament_id"],)).fetchall() if t else []
    finally: conn.close()
    lines=["📅 <b>TOURNAMENT FIXTURES</b>"]
    for f in rows: lines.append(f"\n<b>#{f['fixture_id']} · {esc(f['team1'])} vs {esc(f['team2'])}</b>\n🕒 {esc(f['scheduled_at'])} · <code>{f['venue_chat_id']}</code>\nStatus: {esc(f['status'])}"+(f" · Winner: {esc(f['winner'])}" if f['winner'] else ""))
    await update.effective_message.reply_text("\n".join(lines) if rows else "No fixtures found.",parse_mode="HTML")

async def demotournament_cmd(update, context):
    if not _tour_admin(update.effective_user.id):
        await update.effective_message.reply_text("Owner/Sudo only."); return
    chat=update.effective_chat.id
    # Pre-match sequence previews: these are messages only and do not touch fixtures or match state.
    samples=[
        (None,"⏰ <b>TOURNAMENT MATCH IN 30 MINUTES</b>\n🏆 Spidey Premier Tournament\n⚔️ Mumbai Spiders vs Delhi Knights"),
        (None,"🔒 <b>TOURNAMENT MATCH LOCKED</b>\n\n🏆 Tournament: Spidey Premier Tournament\n⚔️ Match: Mumbai Spiders VS Delhi Knights\n\n⏳ Tournament match starts in 5 minutes!\n\n🚫 Regular cricket match cannot be started here."),
        (None,"🏏 <b>TOURNAMENT MATCH READY</b>\nMumbai Spiders vs Delhi Knights\n\nBoth captains: tap your team's READY button within 10 minutes."),
        (None,"✅ <b>Mumbai Spiders</b> is READY!\nReady: 1/1 · 0/1"),
        (None,"🪙 <b>TOURNAMENT TOSS</b>\nDelhi Knights captain, make the call.\n\n[Demo preview: HEADS / TAILS buttons are not active.]"),
        (None,"🧢 <b>PLAYING XI SUBMISSION</b>\nMumbai Spiders XI submitted. Waiting for Delhi Knights XI."),
    ]
    await update.effective_message.reply_text("🧪 <b>TOURNAMENT PRE-MATCH DEMO</b>\nPreview only — no fixture or match data will change.",parse_mode="HTML")
    for _,caption in samples:
        await context.bot.send_message(chat,caption,parse_mode="HTML")
    # Configured media must not stop the rest of the preview if a file_id is stale or invalid.
    async def _demo_media(key, caption):
        try:
            await send_media(context.bot, chat, key, caption)
        except Exception:
            log.exception("Tournament demo media failed for %s", key)
            try:
                import re
                await context.bot.send_message(chat, re.sub(r"<[^>]*>", "", caption))
            except Exception:
                log.exception("Tournament demo fallback failed for %s", key)

    await _demo_media("TOURNAMENT_CHAMPIONS_MEDIA", "🏆 <b>TOURNAMENT CHAMPIONS</b> 🏆\n\n<b>Mumbai Spiders</b>\n🎖 Spidey Premier Tournament\n\nA journey of passion, a victory of champions.\nThe throne belongs to you!\n\n👥 <b>Winning Squad</b>\n• Demo Player 1\n• Demo Player 2")
    await _demo_media("TOURNAMENT_ORANGE_CAP_MEDIA", "🧡 <b>ORANGE CAP WINNER</b> 🧡\n\n🏆 Demo Batter\n🎖 Spidey Premier Tournament\n\nThe run machine of the tournament!\nConsistency, class and unmatched batting brilliance.\n\n📊 <b>Batting Stats</b>\n🏏 Matches: 5\n🔥 Runs: 420\n💯 Highest Score: 112\n📈 Average: 84.00\n⚡ Strike Rate: 156.72")
    await _demo_media("TOURNAMENT_PURPLE_CAP_MEDIA", "💜 <b>PURPLE CAP WINNER</b> 💜\n\n🏆 Demo Bowler\n🎖 Spidey Premier Tournament\n\nThe ultimate bowling champion!\nA tournament defined by skill, control and wicket-taking brilliance.\n\n📊 <b>Bowling Stats</b>\n🏏 Matches: 5\n🎯 Wickets: 14\n🔥 Best Bowling: 4/12\n📉 Economy: 6.20\n⚡ Average: 11.14")
    await _demo_media("TOURNAMENT_ORANGE_LEAD_MEDIA", "🧡 <b>ORANGE CAP LEAD CHANGE!</b>\n\n👑 New Leader: Demo Batter\n🏏 Total Runs: 420\n\n🔥 A new contender takes the top spot!")
    await _demo_media("TOURNAMENT_PURPLE_LEAD_MEDIA", "💜 <b>PURPLE CAP LEAD CHANGE!</b>\n\n👑 New Leader: Demo Bowler\n🎯 Total Wickets: 14\n\n🔥 The race for Purple Cap has a new leader!")
    await update.effective_message.reply_text("✅ Demo complete. All preview messages were sent; no real tournament data was changed.")

def _tournament_captain_id(tournament_id, team_name, stats_conn=None):
    """Resolve captain from tournament settings, falling back to its linked auction."""
    own_conn = stats_conn is None
    conn = stats_conn or _stats_db()
    try:
        row = conn.execute(
            "SELECT captain_id FROM tournament_teams WHERE tournament_id=? AND lower(team_name)=lower(?) LIMIT 1",
            (tournament_id, team_name)
        ).fetchone()
        captain_id = row["captain_id"] if row else None
        if captain_id not in (None, "", 0, "0"):
            try:
                return int(captain_id)
            except (TypeError, ValueError):
                pass
        tour = conn.execute("SELECT auction_id FROM tournaments WHERE tournament_id=?", (tournament_id,)).fetchone()
        auction_id = tour["auction_id"] if tour else None
    finally:
        if own_conn:
            conn.close()

    # Auction-created captains are the canonical source when tournament captain
    # rows were not manually populated (or were left blank).
    if auction_id:
        auction_conn = _auction_db()
        try:
            auction_team = auction_conn.execute(
                "SELECT captain_id FROM auction_teams WHERE auction_id=? AND lower(team)=lower(?) LIMIT 1",
                (auction_id, team_name)
            ).fetchone()
            if auction_team and auction_team["captain_id"] not in (None, "", 0, "0"):
                return int(auction_team["captain_id"])
        finally:
            auction_conn.close()
    return None


async def _confirm_tournament_ready(fixture_id, chat_id, user_id, expected_side=None):
    """Record only the correct captain's team confirmation."""
    from datetime import datetime
    f = _tour_fixture(chat_id)
    if not f or int(f["fixture_id"]) != int(fixture_id):
        return "No active tournament fixture in this venue.", None, False
    try:
        start_at = datetime.fromisoformat(f["scheduled_at"])
    except (ValueError, TypeError):
        start_at = datetime.now(ZoneInfo("Asia/Kolkata"))
    now = datetime.now(ZoneInfo("Asia/Kolkata"))
    if now < start_at or (now - start_at).total_seconds() > 600:
        return "Ready confirmation opens at the scheduled match time and remains open for 10 minutes.", f, False

    conn = _stats_db()
    try:
        captain1 = _tournament_captain_id(f["tournament_id"], f["team1"], conn)
        captain2 = _tournament_captain_id(f["tournament_id"], f["team2"], conn)
        if captain1 == int(user_id):
            col, side = "ready1", "1"
        elif captain2 == int(user_id):
            col, side = "ready2", "2"
        else:
            return "Only the two team captains can confirm Ready. Check the saved auction captain or use /setcaptain TEAM_NAME USER_ID.", f, False
        if expected_side and side != str(expected_side):
            return "This READY button belongs to the other team. Tap your own team's button.", f, False

        current = conn.execute("SELECT * FROM tournament_fixtures WHERE fixture_id=?", (f["fixture_id"],)).fetchone()
        if current[col]:
            return "Your team is already marked READY.", current, False
        conn.execute(f"UPDATE tournament_fixtures SET {col}=1,status='ready' WHERE fixture_id=?", (f["fixture_id"],))
        conn.commit()
        row = conn.execute("SELECT * FROM tournament_fixtures WHERE fixture_id=?", (f["fixture_id"],)).fetchone()
    finally:
        conn.close()

    team = f["team1"] if col == "ready1" else f["team2"]
    return f"✅ {esc(team)} is READY!", row, bool(row["ready1"] and row["ready2"])

async def _after_tournament_ready(context, fixture, both_ready):
    if both_ready:
        kb=InlineKeyboardMarkup([[InlineKeyboardButton("🪙 HEADS",callback_data=f"tourcall:heads:{fixture['fixture_id']}"),InlineKeyboardButton("🪙 TAILS",callback_data=f"tourcall:tails:{fixture['fixture_id']}")]])
        await context.bot.send_message(fixture["venue_chat_id"],f"🪙 <b>TOURNAMENT TOSS</b>\n{esc(fixture['team2'])} captain, make the call.",parse_mode="HTML",reply_markup=kb)

async def ready_cmd(update, context):
    # Backward-compatible text command; the match-ready announcement uses inline buttons.
    f=_tour_fixture(update.effective_chat.id)
    if not f:
        await update.effective_message.reply_text("No active tournament fixture in this venue."); return
    message, row, both_ready = await _confirm_tournament_ready(f["fixture_id"], update.effective_chat.id, update.effective_user.id)
    await update.effective_message.reply_text(message,parse_mode="HTML")
    if row: await _after_tournament_ready(context,row,both_ready)

async def tourready_callback(update, context):
    q = update.callback_query
    try:
        _, fid_text, side = q.data.split(":", 2)
        fid = int(fid_text)
        if side not in {"1", "2"}:
            raise ValueError
    except Exception:
        await q.answer("Invalid Ready button.", show_alert=True)
        return

    message, fixture, both_ready = await _confirm_tournament_ready(
        fid, q.message.chat_id, q.from_user.id, expected_side=side
    )
    if fixture is None or message.startswith(("Ready confirmation", "Only the two", "This READY", "Your team is already", "No active")):
        await q.answer(message, show_alert=True)
        return

    await q.answer("Your team is marked READY!")
    conn = _stats_db()
    try:
        row = conn.execute("SELECT * FROM tournament_fixtures WHERE fixture_id=?", (fid,)).fetchone()
    finally:
        conn.close()

    # Keep both buttons visible and update only the team's own status in-place.
    buttons = [[
        InlineKeyboardButton(
            f"{ '✅' if row['ready1'] else '⏳' } {fixture['team1']}",
            callback_data=f"tourready:{fid}:1"
        ),
        InlineKeyboardButton(
            f"{ '✅' if row['ready2'] else '⏳' } {fixture['team2']}",
            callback_data=f"tourready:{fid}:2"
        )
    ]]
    try:
        await q.edit_message_reply_markup(reply_markup=InlineKeyboardMarkup(buttons))
    except Exception:
        log.exception("Could not update tournament READY keyboard for fixture %s", fid)

    if both_ready:
        await _after_tournament_ready(context, row, True)

async def tourcall_callback(update, context):
    q=update.callback_query
    try: _,call,fid=q.data.split(":"); fid=int(fid)
    except Exception: await q.answer("Invalid toss.",show_alert=True); return
    conn=_stats_db()
    try:
        f=conn.execute("SELECT * FROM tournament_fixtures WHERE fixture_id=?",(fid,)).fetchone()
        if not f or f["venue_chat_id"]!=q.message.chat_id or not (f["ready1"] and f["ready2"]): await q.answer("Fixture not ready.",show_alert=True); return
        captain_id = _tournament_captain_id(f["tournament_id"], f["team2"], conn)
        if captain_id != q.from_user.id: await q.answer("Only Team 2 captain can call.",show_alert=True); return
        coin=random.choice(["heads","tails"]); winner=f["team2"] if call==coin else f["team1"]
        conn.execute("UPDATE tournament_fixtures SET toss_winner=? WHERE fixture_id=?",(winner,fid)); conn.commit()
    finally: conn.close()
    for job in context.job_queue.get_jobs_by_name(f"tour-toss-{fid}"):
        job.schedule_removal()
    context.job_queue.run_once(tournament_toss_timeout, 600, data={"fixture_id": fid}, name=f"tour-toss-{fid}")
    kb=InlineKeyboardMarkup([[InlineKeyboardButton("🏏 BAT",callback_data=f"tourchoice:bat:{fid}"),InlineKeyboardButton("🥎 BOWL",callback_data=f"tourchoice:bowl:{fid}")]])
    await q.answer(); await q.edit_message_text(f"🪙 {coin.upper()}! {esc(winner)} wins the toss. Choose BAT or BOWL within 10 minutes.",parse_mode="HTML",reply_markup=kb)

async def tourchoice_callback(update, context):
    q=update.callback_query
    try: _,choice,fid=q.data.split(":"); fid=int(fid)
    except Exception: await q.answer("Invalid choice.",show_alert=True); return
    conn=_stats_db()
    try:
        f=conn.execute("SELECT * FROM tournament_fixtures WHERE fixture_id=?",(fid,)).fetchone()
        if not f or not f["toss_winner"]: await q.answer("Toss unavailable.",show_alert=True); return
        cap=conn.execute("SELECT captain_id,vice_captain_id FROM tournament_teams WHERE tournament_id=? AND team_name=?",(f["tournament_id"],f["toss_winner"])).fetchone()
        if not cap or q.from_user.id not in (cap[0], cap[1]): await q.answer("Only the toss-winning captain or vice-captain can choose.",show_alert=True); return
        conn.execute("UPDATE tournament_fixtures SET toss_choice=? WHERE fixture_id=?",(choice,fid)); conn.commit()
    finally: conn.close()
    for job in context.job_queue.get_jobs_by_name(f"tour-toss-{fid}"):
        job.schedule_removal()
    context.job_queue.run_once(tournament_xi_timeout, 600, data={"fixture_id": fid}, name=f"tour-xi-{fid}")
    await q.answer("Decision saved. XI submission window: 10 minutes.")
    await q.message.reply_text("📋 Submit each team's Playing XI within 10 minutes using /xi TEAM_NAME ID,ID,...\nTeam 1 XI opens first, then Team 2.")

async def xi_cmd(update, context):
    raw=" ".join(context.args); parts=raw.rsplit(" ",1)
    if len(parts)!=2: await update.effective_message.reply_text("Usage: /xi TEAM_NAME ID,ID,ID,..."); return
    team,idsraw=parts
    try: ids=[int(x.strip()) for x in idsraw.split(",") if x.strip()]
    except ValueError: await update.effective_message.reply_text("Use numeric Telegram user IDs separated by commas."); return
    if not ids or len(set(ids))!=len(ids): await update.effective_message.reply_text("Playing XI must contain unique user IDs."); return
    conn=_stats_db()
    try:
        f=_tour_fixture(update.effective_chat.id)
        if not f: await update.effective_message.reply_text("No live tournament fixture."); return
        if not f["toss_choice"]:
            await update.effective_message.reply_text("Toss decision is still pending."); return
        tour = conn.execute("SELECT playing_size FROM tournaments WHERE tournament_id=?", (f["tournament_id"],)).fetchone()
        playing_size = int(tour["playing_size"] or 11) if tour else 11
        if len(ids) != playing_size:
            await update.effective_message.reply_text(f"Each team must submit exactly {playing_size} players. You submitted {len(ids)}."); return
        if team not in (f["team1"],f["team2"]): await update.effective_message.reply_text("Team name does not match fixture."); return
        cap=conn.execute("SELECT captain_id,vice_captain_id FROM tournament_teams WHERE tournament_id=? AND team_name=?",(f["tournament_id"],team)).fetchone()
        if not cap or update.effective_user.id not in (cap[0],cap[1]): await update.effective_message.reply_text("Only that team's captain or vice-captain can submit its XI."); return
        col="xi1" if team==f["team1"] else "xi2"
        if col=="xi2" and not json.loads(f["xi1"] or "[]"): await update.effective_message.reply_text("Team 1 must submit XI first."); return
        conn.execute(f"UPDATE tournament_fixtures SET {col}=? WHERE fixture_id=?",(json.dumps(ids),f["fixture_id"])); conn.commit()
        row=conn.execute("SELECT * FROM tournament_fixtures WHERE fixture_id=?",(f["fixture_id"],)).fetchone()
    finally: conn.close()
    await update.effective_message.reply_text(f"✅ {esc(team)} Playing XI saved ({len(ids)} players).",parse_mode="HTML")
    if row["xi1"]!="[]" and row["xi2"]!="[]":
        for job in context.job_queue.get_jobs_by_name(f"tour-xi-{row['fixture_id']}"):
            job.schedule_removal()
        if update.effective_chat.id in TEAM_MATCHES and TEAM_MATCHES[update.effective_chat.id].phase != "finished":
            await update.effective_message.reply_text("A Team Mode match is already active in this group; tournament XI was saved but not launched.")
            return
        conn=_stats_db()
        try:
            captains={r["team_name"]:(r["captain_id"],r["vice_captain_id"]) for r in conn.execute("SELECT * FROM tournament_teams WHERE tournament_id=?",(row["tournament_id"],))}
            cap1_pair,cap2_pair=captains.get(row["team1"],(None,None)),captains.get(row["team2"],(None,None))
            xi1_ids=json.loads(row["xi1"]); xi2_ids=json.loads(row["xi2"])
            cap1=cap1_pair[0] if cap1_pair[0] in xi1_ids else cap1_pair[1]
            cap2=cap2_pair[0] if cap2_pair[0] in xi2_ids else cap2_pair[1]
            if not cap1 or not cap2:
                await update.effective_message.reply_text("Each Playing XI must include its captain or vice-captain. Correct the XI and submit again.")
                return
            conn.execute("UPDATE tournament_fixtures SET status='live' WHERE fixture_id=?",(row["fixture_id"],)); conn.commit()
        finally: conn.close()
        roster_a=[]; roster_b=[]
        for uid in json.loads(row["xi1"])+json.loads(row["xi2"]):
            try:
                member=await context.bot.get_chat_member(update.effective_chat.id,uid)
                u=member.user
                obj=SimpleNamespace(id=u.id,full_name=u.full_name,first_name=u.first_name,username=u.username)
            except Exception:
                obj=SimpleNamespace(id=uid,full_name=f"Player {uid}",first_name=f"Player {uid}",username=None)
            (roster_a if uid in json.loads(row["xi1"]) else roster_b).append(obj)
        tm=TeamMatch(chat_id=update.effective_chat.id,host_id=cap1,host_name=roster_a[0].full_name,code=f"tour-{row['fixture_id']}",overs=5)
        tm.teams={"a":{u.id:u for u in roster_a},"b":{u.id:u for u in roster_b}}
        tm.captains={"a":cap1,"b":cap2}; tm.team_names={"a":row["team1"],"b":row["team2"]}
        winner_side="a" if row["toss_winner"]==row["team1"] else "b"
        tm.batting_team=winner_side if row["toss_choice"]=="bat" else ("b" if winner_side=="a" else "a")
        tm.bowling_team="b" if tm.batting_team=="a" else "a"
        tm.first_innings_side=tm.batting_team; tm.phase="lineup"; tm.match_started=True
        TEAM_MATCHES[tm.chat_id]=tm
        await context.bot.send_message(tm.chat_id,
            f"🏏 <b>TOURNAMENT MATCH STARTED!</b>\n\n🏆 {esc(row['tournament_name'])}\n⚔️ {esc(row['team1'])} vs {esc(row['team2'])}\n\n🪙 Toss: {esc(row['toss_winner'])} chose to {esc(row['toss_choice'])}.\n\n{team_lineup_text(tm,tm.batting_team)}",
            parse_mode="HTML")
        await send_media(context.bot,tm.chat_id,"bowling_squad",team_lineup_text(tm,tm.bowling_team))

async def tournament_cmd(update, context):
    conn = _stats_db()
    try:
        t = _active_tournament(conn)
    finally:
        conn.close()
    if not t:
        await update.effective_message.reply_text("No active tournament. Create one through /setupauction.")
        return
    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton("🏏 TOP BATTER", callback_data="tourboard:topbatters"), InlineKeyboardButton("🥎 TOP BOWLER", callback_data="tourboard:topbowlers")],
        [InlineKeyboardButton("💥 MOST 4", callback_data="tourboard:fours"), InlineKeyboardButton("💥 MOST 6", callback_data="tourboard:sixes")],
        [InlineKeyboardButton("📊 FIXTURES", callback_data="tourboard:fixtures"), InlineKeyboardButton("⭐️ POINTS TABLE", callback_data="tourboard:points")],
    ])
    await update.effective_message.reply_text(
        f"🏆 <b>TOURNAMENT DASHBOARD</b>\n\n🎖 {esc(t['name'])}",
        parse_mode="HTML", reply_markup=kb)

async def tourboard_callback(update, context):
    q = update.callback_query
    key = q.data.split(":", 1)[1]
    conn = _stats_db()
    try:
        t = _active_tournament(conn)
        if not t:
            await q.answer("No active tournament.", show_alert=True)
            return
        tid = t["tournament_id"]
        if key == "back":
            kb = InlineKeyboardMarkup([
                [InlineKeyboardButton("🏏 TOP BATTER", callback_data="tourboard:topbatters"), InlineKeyboardButton("🥎 TOP BOWLER", callback_data="tourboard:topbowlers")],
                [InlineKeyboardButton("💥 MOST 4", callback_data="tourboard:fours"), InlineKeyboardButton("💥 MOST 6", callback_data="tourboard:sixes")],
                [InlineKeyboardButton("📊 FIXTURES", callback_data="tourboard:fixtures"), InlineKeyboardButton("⭐️ POINTS TABLE", callback_data="tourboard:points")],
            ])
            await q.answer()
            await q.edit_message_text(f"🏆 <b>TOURNAMENT DASHBOARD</b>\n\n🎖 {esc(t['name'])}", parse_mode="HTML", reply_markup=kb)
            return
        if key == "fixtures":
            rows = conn.execute("SELECT * FROM tournament_fixtures WHERE tournament_id=? ORDER BY scheduled_at", (tid,)).fetchall()
            body = "\n".join(f"{r['team1']} vs {r['team2']} — {r['status']}" + (f" · Winner: {r['winner']}" if r['winner'] else "") for r in rows) or "No fixtures."
            heading = "📊 FIXTURES"
        elif key == "points":
            fs = conn.execute("SELECT team1,team2,winner FROM tournament_fixtures WHERE tournament_id=? AND status='completed'", (tid,)).fetchall()
            registered = conn.execute("SELECT team_name,forfeited FROM tournament_teams WHERE tournament_id=?", (tid,)).fetchall()
            table = {r["team_name"]: {"p":0,"w":0,"l":0,"d":0,"pts":0,"forfeited":int(r["forfeited"] or 0)} for r in registered}
            for f in fs:
                for team in (f["team1"], f["team2"]):
                    table.setdefault(team, {"p":0,"w":0,"l":0,"d":0,"pts":0,"forfeited":0})["p"] += 1
                if f["winner"] == "Draw":
                    for team in (f["team1"], f["team2"]): table[team]["d"] += 1; table[team]["pts"] += 1
                elif f["winner"] in table:
                    table[f["winner"]]["w"] += 1; table[f["winner"]]["pts"] += 2
                    loser = f["team2"] if f["winner"] == f["team1"] else f["team1"]
                    table[loser]["l"] += 1
            ranked = sorted(table.items(), key=lambda x:(x[1]["forfeited"],-x[1]["pts"],-x[1]["w"]))
            body = "\n".join(f"{i}. <b>{esc(team)}</b> — {v['p']} P · {v['w']} W · {v['l']} L · {v['d']} D · {v['pts']} Pts" for i,(team,v) in enumerate(ranked,1)) or "No teams registered."
            heading = "⭐️ POINTS TABLE"
        else:
            rows = conn.execute("SELECT * FROM tournament_player_stats WHERE tournament_id=?", (tid,)).fetchall()
            if key in ("topbatters", "runs"):
                ranked = sorted(rows, key=lambda r:(r["runs"], r["balls"]), reverse=True)[:10]
                heading = "🏏 TOP BATTERS"
                body = "\n".join((f"{['🥇','🥈','🥉'][i]} <b>{mention(r['user_id'],r['player_name'])}</b>\n     ╰• {r['runs']} runs · SR {(r['runs']*100/r['balls'] if r['balls'] else 0):.1f} ({r['balls']}b)" if i < 3 else f"{i+1}. <b>{mention(r['user_id'],r['player_name'])}</b>\n     ╰• {r['runs']} runs · SR {(r['runs']*100/r['balls'] if r['balls'] else 0):.1f} ({r['balls']}b)") for i,r in enumerate(ranked)) or "No stats yet."
            elif key in ("topbowlers", "wickets"):
                ranked = sorted(rows, key=lambda r:(r["wickets"], -(r["conceded"]/r["wickets"] if r["wickets"] else 9999)), reverse=True)[:10]
                heading = "🥎 TOP BOWLERS"
                body = "\n".join((f"{['🥇','🥈','🥉'][i]} <b>{mention(r['user_id'],r['player_name'])}</b>\n     ╰• {r['wickets']} wickets · Econ {(r['conceded']*6/r['bowl_balls'] if r['bowl_balls'] else 0):.2f} ({r['bowl_balls']//6}.{r['bowl_balls']%6} ov)" if i < 3 else f"{i+1}. <b>{mention(r['user_id'],r['player_name'])}</b>\n     ╰• {r['wickets']} wickets · Econ {(r['conceded']*6/r['bowl_balls'] if r['bowl_balls'] else 0):.2f} ({r['bowl_balls']//6}.{r['bowl_balls']%6} ov)") for i,r in enumerate(ranked)) or "No stats yet."
            elif key in ("fours", "sixes"):
                col = key
                ranked = sorted(rows, key=lambda r:(r[col], r["runs"]), reverse=True)[:10]
                heading = "💥 MOST 4" if key == "fours" else "💥 MOST 6"
                body = "\n".join(f"{i+1}. {mention(r['user_id'],r['player_name'])} — {r[col]}" for i,r in enumerate(ranked)) or "No stats yet."
            else:
                heading, body = "TOURNAMENT", "No data."
    finally:
        conn.close()
    await q.answer()
    back_kb = InlineKeyboardMarkup([[InlineKeyboardButton("↩️ Back", callback_data="tourboard:back")]])
    await q.edit_message_text(f"<b>{heading}</b>\n\n{body}", parse_mode="HTML", reply_markup=back_kb)

async def tourstats_cmd(update, context):
    conn = _stats_db()
    try:
        t = _active_tournament(conn)
        rows = conn.execute("SELECT * FROM tournament_player_stats WHERE tournament_id=?", (t["tournament_id"],)).fetchall() if t else []
    finally:
        conn.close()
    if not t:
        await update.effective_message.reply_text("No active tournament.")
        return
    def best(metric, eligible=None, reverse=True):
        pool = [r for r in rows if eligible is None or eligible(r)]
        return (max(pool, key=metric) if reverse else min(pool, key=metric)) if pool else None
    orange = best(lambda r:r["runs"])
    purple = best(lambda r:r["wickets"])
    def show(r, value):
        return f"{mention(r['user_id'],r['player_name'])} ({value})" if r else "N/A"
    lines = [f"🏆 <b>{esc(t['name'])} — Spidey TOUR STATS</b>", "<i>Current tournament · live records</i>", "", "👑 <b>Spidey Tour Leaders:</b>",
             f"      🟠 Orange Cap: {show(orange, str(orange['runs'])+' runs' if orange else '')}",
             f"      🟣 Purple Cap: {show(purple, str(purple['wickets'])+' wkts' if purple else '')}", "", "🏏 <b>Batting:</b>"]
    batting = [
        ("💥 Most Fours", lambda r:r["fours"], lambda r:r["fours"]>0, True, ""),
        ("🚀 Most Sixes", lambda r:r["sixes"], lambda r:r["sixes"]>0, True, ""),
        ("🌟 Most Fifties", lambda r:r["fifties"], lambda r:r["fifties"]>0, True, ""),
        ("💯 Most Centuries", lambda r:r["hundreds"], lambda r:r["hundreds"]>0, True, ""),
        ("⚡ Fastest Fifty", lambda r:r["fastest_fifty_balls"], lambda r:r["fastest_fifty_balls"]>0, False, " balls"),
        ("🏎️ Fastest Century", lambda r:r["fastest_hundred_balls"], lambda r:r["fastest_hundred_balls"]>0, False, " balls"),
        ("🔝 Highest Score", lambda r:r["highest_score"], lambda r:r["highest_score"]>0, True, ""),
        ("📈 Best Strike Rate", lambda r:r["runs"]*100/r["balls"] if r["balls"] else 0, lambda r:r["balls"]>0, True, ""),
        ("⚖️ Best Average", lambda r:r["runs"]/r["outs"] if r["outs"] else r["runs"], lambda r:r["runs"]>0, True, ""),
    ]
    for label, metric, eligible, reverse, suffix in batting:
        r = best(metric, eligible, reverse)
        if r:
            val = metric(r)
            value = f"{val:.1f}" if label == "📈 Best Strike Rate" else f"{val:.2f}" if label == "⚖️ Best Average" else f"{int(val)}{suffix}"
            lines.append(f"      {label}: {show(r, value)}")
        else:
            lines.append(f"      {label}: N/A")
    lines += ["", "🥎 <b>Bowling:</b>"]
    bowling = [
        ("🧱 Most Maidens", lambda r:r["maidens"], lambda r:r["maidens"]>0, True, ""),
        ("⚫ Most Dot Balls", lambda r:r["dot_balls"], lambda r:r["dot_balls"]>0, True, ""),
        ("⚖️ Best Average", lambda r:r["conceded"]/r["wickets"] if r["wickets"] else 999999, lambda r:r["wickets"]>0, False, ""),
        ("💎 Best Economy", lambda r:r["conceded"]*6/r["bowl_balls"] if r["bowl_balls"] else 999999, lambda r:r["bowl_balls"]>0, False, ""),
        ("🎯 Best Strike-Rate", lambda r:r["bowl_balls"]/r["wickets"] if r["wickets"] else 999999, lambda r:r["wickets"]>0, False, ""),
        ("🏅 Best Figures", lambda r:(r["best_bowling_wickets"],-r["best_bowling_runs"]), lambda r:r["best_bowling_wickets"]>0, True, ""),
        ("🩸 Most Runs Conceded", lambda r:r["conceded"], lambda r:r["conceded"]>0, True, ""),
        ("🧣 Hat-tricks", lambda r:r["hat_tricks"], lambda r:r["hat_tricks"]>0, True, ""),
    ]
    for label, metric, eligible, reverse, suffix in bowling:
        r = best(metric, eligible, reverse)
        if r:
            if label == "🏅 Best Figures": value = f"{r['best_bowling_wickets']}/{r['best_bowling_runs']}"
            elif label == "🩸 Most Runs Conceded": value = f"{r['conceded']} runs · {r['bowl_balls']//6}.{r['bowl_balls']%6} ov"
            elif label == "⚖️ Best Average": value = f"{metric(r):.1f}"
            elif label == "💎 Best Economy": value = f"{metric(r):.2f}"
            elif label == "🎯 Best Strike-Rate": value = f"{metric(r):.1f}"
            else: value = str(int(metric(r)))
            lines.append(f"      {label}: {show(r, value)}")
        else:
            lines.append(f"      {label}: N/A")
    await update.effective_message.reply_text("\n".join(lines), parse_mode="HTML")

async def mytourstats_cmd(update, context):
    conn = _stats_db()
    try:
        t = _active_tournament(conn)
        row = conn.execute("SELECT * FROM tournament_player_stats WHERE tournament_id=? AND user_id=?", (t["tournament_id"], update.effective_user.id)).fetchone() if t else None
        rows = conn.execute("SELECT * FROM tournament_player_stats WHERE tournament_id=?", (t["tournament_id"],)).fetchall() if t else []
    finally:
        conn.close()
    if not t:
        await update.effective_message.reply_text("No active tournament.")
        return
    if not row:
        await update.effective_message.reply_text(f"No tournament stats yet for {update.effective_user.full_name}.")
        return
    run_rank = 1 + sum(1 for r in rows if r["runs"] > row["runs"])
    wicket_rank = 1 + sum(1 for r in rows if r["wickets"] > row["wickets"])
    orange_lead = max((r["runs"] for r in rows), default=0) - row["runs"]
    purple_lead = max((r["wickets"] for r in rows), default=0) - row["wickets"]
    avg = row["runs"] / row["outs"] if row["outs"] else float(row["runs"])
    sr = row["runs"] * 100 / row["balls"] if row["balls"] else 0
    econ = row["conceded"] * 6 / row["bowl_balls"] if row["bowl_balls"] else 0
    overs = f"{row['bowl_balls']//6}.{row['bowl_balls']%6}"
    text = (f"👤 <b>Player:</b> {mention(row['user_id'],row['player_name'])}\n🆔 <b>ID:</b> <code>{row['user_id']}</code>\n🏆 <b>Tournament:</b> {esc(t['name'])}\n\n"
            f"🟠 <b>Orange Cap Race:</b> #{run_rank} · {row['runs']} runs\n    📉 {orange_lead} runs behind leader\n\n"
            f"🟣 <b>Purple Cap Race:</b> #{wicket_rank} · {row['wickets']} wickets\n    📉 {purple_lead} wickets behind leader\n\n"
            f"🏏 <b>Batting:</b>\n    🔝 Highest: {row['highest_score']} ({row['highest_score_balls']}b)\n    🥈 Total Runs: {row['runs']}\n    ⚖️ Average: {avg:.2f}\n    ⚡ Strike Rate: {sr:.2f}\n    💥 6s: {row['sixes']} | 4s: {row['fours']}\n    💯 100s: {row['hundreds']} | 50s: {row['fifties']}\n\n"
            f"🥎 <b>Bowling:</b>\n    ☠️ Wickets: {row['wickets']}\n    🧣 Hat-Tricks: {row['hat_tricks']}\n    🧤 Catches: {row['catches']}\n    ⏳ Overs: {overs}\n    📉 Economy: {econ:.2f}\n\n"
            f"🏆 <b>Matches & Awards:</b>\n    👥 Tour Matches: {row['matches']}\n    🎉 MOTM Awards: {row['motm']}\n    ✅ Wins: {row['wins']} | ❌ Losses: {row['losses']}")
    await update.effective_message.reply_text(text, parse_mode="HTML")


async def tournament_final_awards_job(context):
    tid=int(context.job.data["tournament_id"])
    conn=_stats_db()
    try:
        t=conn.execute("SELECT * FROM tournaments WHERE tournament_id=?",(tid,)).fetchone()
        if not t: return
        fixtures=conn.execute("SELECT team1,team2,winner FROM tournament_fixtures WHERE tournament_id=? AND status='completed'",(tid,)).fetchall()
        points={}
        for f in fixtures:
            for team in (f["team1"],f["team2"]): points.setdefault(team,0)
            if f["winner"]=="Draw":
                points[f["team1"]]+=1; points[f["team2"]]+=1
            elif f["winner"] in points: points[f["winner"]]+=2
        champion=max(points,key=points.get) if points else "No winner"
        squad=conn.execute("SELECT user_id,player_name FROM tournament_player_stats WHERE tournament_id=? AND team_name=? ORDER BY runs DESC",(tid,champion)).fetchall()
        orange=conn.execute("SELECT * FROM tournament_player_stats WHERE tournament_id=? ORDER BY runs DESC LIMIT 1",(tid,)).fetchone()
        purple=conn.execute("SELECT * FROM tournament_player_stats WHERE tournament_id=? ORDER BY wickets DESC LIMIT 1",(tid,)).fetchone()
        venue=conn.execute("SELECT venue_chat_id FROM tournament_fixtures WHERE tournament_id=? ORDER BY fixture_id DESC LIMIT 1",(tid,)).fetchone()
        chat=venue[0] if venue else None
    finally: conn.close()
    if not chat: return
    squad_text="\\n".join(f"• {mention(r['user_id'],r['player_name'])}" for r in squad) or "Squad details unavailable."
    await send_media(context.bot,chat,"TOURNAMENT_CHAMPIONS_MEDIA",
        f"🏆 <b>TOURNAMENT CHAMPIONS</b> 🏆\\n\\n<b>{esc(champion)}</b>\\n🎖 {esc(t['name'])}\\n\\nA journey of passion, a victory of champions.\\nThe throne belongs to you!\\n\\n👥 <b>Winning Squad</b>\\n{squad_text}")
    await asyncio.sleep(60)
    if orange:
        avg=orange["runs"]/orange["outs"] if orange["outs"] else orange["runs"]
        sr=orange["runs"]*100/orange["balls"] if orange["balls"] else 0
        await send_media(context.bot,chat,"TOURNAMENT_ORANGE_CAP_MEDIA",
            f"🧡 <b>ORANGE CAP WINNER</b> 🧡\\n\\n🏆 {mention(orange['user_id'],orange['player_name'])}\\n🎖 {esc(t['name'])}\\n\\nThe run machine of the tournament!\\nConsistency, class and unmatched batting brilliance.\\n\\n📊 <b>Batting Stats</b>\\n🏏 Matches: {orange['matches']}\\n🔥 Runs: {orange['runs']}\\n💯 Highest Score: —\\n📈 Average: {avg:.2f}\\n⚡ Strike Rate: {sr:.2f}")
    await asyncio.sleep(60)
    if purple:
        econ=purple["conceded"]*6/purple["bowl_balls"] if purple["bowl_balls"] else 0
        avg=purple["conceded"]/purple["wickets"] if purple["wickets"] else 0
        await send_media(context.bot,chat,"TOURNAMENT_PURPLE_CAP_MEDIA",
            f"💜 <b>PURPLE CAP WINNER</b> 💜\\n\\n🏆 {mention(purple['user_id'],purple['player_name'])}\\n🎖 {esc(t['name'])}\\n\\nThe ultimate bowling champion!\\nA tournament defined by skill, control and wicket-taking brilliance.\\n\\n📊 <b>Bowling Stats</b>\\n🏏 Matches: {purple['matches']}\\n🎯 Wickets: {purple['wickets']}\\n🔥 Best Bowling: —\\n📉 Economy: {econ:.2f}\\n⚡ Average: {avg:.2f}")

async def tournament_purple_lead_job(context):
    d=context.job.data
    await send_media(context.bot,d["chat_id"],"TOURNAMENT_PURPLE_LEAD_MEDIA",
        f"💜 <b>PURPLE CAP LEAD CHANGE!</b>\n\n👑 New Leader: {mention(d['user_id'],d['player_name'])}\n🎯 Total Wickets: {d['wickets']}\n\n🔥 The race for Purple Cap has a new leader!")

async def tournament_scheduler_job(context):
    from datetime import datetime, timedelta
    now=datetime.now(ZoneInfo("Asia/Kolkata"))
    conn=_stats_db()
    try:
        rows=conn.execute("SELECT f.*,t.name tournament_name FROM tournament_fixtures f JOIN tournaments t USING(tournament_id) WHERE f.status IN ('scheduled','ready')").fetchall()
        for f in rows:
            try: dt=datetime.fromisoformat(f["scheduled_at"])
            except ValueError: continue
            delta=(dt-now).total_seconds(); chat=f["venue_chat_id"]
            if 0<delta<=1800 and not f["reminder30"]:
                conn.execute("UPDATE tournament_fixtures SET reminder30=1 WHERE fixture_id=?",(f["fixture_id"],))
                await context.bot.send_message(chat,f"⏰ <b>TOURNAMENT MATCH IN 30 MINUTES</b>\n🏆 {esc(f['tournament_name'])}\n⚔️ {esc(f['team1'])} vs {esc(f['team2'])}",parse_mode="HTML")
            if 0<delta<=300 and not f["reminder5"]:
                conn.execute("UPDATE tournament_fixtures SET reminder5=1 WHERE fixture_id=?",(f["fixture_id"],))
                await context.bot.send_message(chat,f"🔒 <b>TOURNAMENT MATCH LOCKED</b>\n\n🏆 Tournament: {esc(f['tournament_name'])}\n⚔️ Match: {esc(f['team1'])} VS {esc(f['team2'])}\n\n⏳ Tournament match starts in 5 minutes!\n\n🚫 Regular cricket match cannot be started here.",parse_mode="HTML")
            if delta<=0 and not f["started_notice"]:
                conn.execute("UPDATE tournament_fixtures SET started_notice=1 WHERE fixture_id=?",(f["fixture_id"],))
                cap_conn = _stats_db()
                try:
                    cap1 = _tournament_captain_id(f["tournament_id"], f["team1"], cap_conn)
                    cap2 = _tournament_captain_id(f["tournament_id"], f["team2"], cap_conn)
                finally:
                    cap_conn.close()
                ready_kb=InlineKeyboardMarkup([[InlineKeyboardButton(f"⏳ {f['team1']} READY",callback_data=f"tourready:{f['fixture_id']}:1"),InlineKeyboardButton(f"⏳ {f['team2']} READY",callback_data=f"tourready:{f['fixture_id']}:2")]])
                ready_caption=(
                    "🏏 <b>TOURNAMENT MATCH READY!</b>\n\n"
                    f"⚔️ {esc(f['team1'])} vs {esc(f['team2'])}\n\n"
                    f"👑 {esc(f['team1'])} Team Captain: {mention(cap1, str(cap1)) if cap1 else '—'}\n"
                    f"👑 {esc(f['team2'])} Team Captain: {mention(cap2, str(cap2)) if cap2 else '—'}\n\n"
                    "⏳ Both captains must tap their respective team's READY button within 10 minutes."
                )
                await context.bot.send_message(chat,ready_caption,parse_mode="HTML",reply_markup=ready_kb)
                context.job_queue.run_once(tournament_ready_timeout,600,data={"fixture_id":f["fixture_id"],"chat_id":chat},name=f"tour-ready-{f['fixture_id']}")
        # Once all fixtures scheduled for today are completed, publish only genuine cap-leader changes.
        today=now.date().isoformat()
        active_tours=conn.execute("SELECT * FROM tournaments WHERE status='active'").fetchall()
        for tour in active_tours:
            if tour["daily_lead_date"]==today: continue
            all_fixtures=conn.execute("SELECT * FROM tournament_fixtures WHERE tournament_id=?",(tour["tournament_id"],)).fetchall()
            todays=[]
            for fixture_row in all_fixtures:
                try: fixture_date=datetime.fromisoformat(fixture_row["scheduled_at"]).date().isoformat()
                except ValueError: continue
                if fixture_date==today: todays.append(fixture_row)
            if not todays or any(x["status"]!="completed" for x in todays): continue
            orange=conn.execute("SELECT user_id,player_name,runs FROM tournament_player_stats WHERE tournament_id=? ORDER BY runs DESC LIMIT 1",(tour["tournament_id"],)).fetchone()
            purple=conn.execute("SELECT user_id,player_name,wickets FROM tournament_player_stats WHERE tournament_id=? ORDER BY wickets DESC LIMIT 1",(tour["tournament_id"],)).fetchone()
            venue=conn.execute("SELECT venue_chat_id FROM tournament_fixtures WHERE tournament_id=? ORDER BY fixture_id DESC LIMIT 1",(tour["tournament_id"],)).fetchone()
            if venue:
                orange_changed=bool(orange and orange["user_id"]!=tour["last_orange_leader"])
                purple_changed=bool(purple and purple["user_id"]!=tour["last_purple_leader"])
                if orange_changed:
                    await send_media(context.bot,venue[0],"TOURNAMENT_ORANGE_LEAD_MEDIA",f"🧡 <b>ORANGE CAP LEAD CHANGE!</b>\n\n👑 New Leader: {mention(orange['user_id'],orange['player_name'])}\n🏏 Total Runs: {orange['runs']}\n\n🔥 A new contender takes the top spot!")
                if purple_changed:
                    if orange_changed:
                        context.job_queue.run_once(tournament_purple_lead_job,60,data={"chat_id":venue[0],"user_id":purple["user_id"],"player_name":purple["player_name"],"wickets":purple["wickets"]})
                    else:
                        await send_media(context.bot,venue[0],"TOURNAMENT_PURPLE_LEAD_MEDIA",f"💜 <b>PURPLE CAP LEAD CHANGE!</b>\n\n👑 New Leader: {mention(purple['user_id'],purple['player_name'])}\n🎯 Total Wickets: {purple['wickets']}\n\n🔥 The race for Purple Cap has a new leader!")
            conn.execute("UPDATE tournaments SET last_orange_leader=?,last_purple_leader=?,daily_lead_date=? WHERE tournament_id=?",(orange["user_id"] if orange else None,purple["user_id"] if purple else None,today,tour["tournament_id"]))
        conn.commit()
    finally: conn.close()

async def forfeit_cmd(update, context):
    if not _auction_admin(update.effective_user.id):
        await update.effective_message.reply_text("Owner/Sudo only.")
        return
    if len(context.args) != 1:
        await update.effective_message.reply_text("Usage: /forfeit TEAM_CODE")
        return
    code = context.args[0].strip().upper()
    conn = _stats_db()
    try:
        tour = _active_tournament(conn)
        if not tour:
            await update.effective_message.reply_text("No active tournament.")
            return
        teams = conn.execute("SELECT * FROM tournament_teams WHERE tournament_id=?", (tour["tournament_id"],)).fetchall()
        target = next((r for r in teams if r["team_name"].strip().upper() == code), None)
        # Auction team code is the public short code used in /forfeit (e.g. RCB).
        if not target:
            auc_conn = _auction_db()
            try:
                auc = auc_conn.execute("SELECT auction_id FROM auctions WHERE chat_id=? ORDER BY auction_id DESC LIMIT 1", (update.effective_chat.id,)).fetchone()
                if auc:
                    ateam = auc_conn.execute("SELECT team FROM auction_teams WHERE auction_id=? AND upper(team_code)=?", (auc["auction_id"], code)).fetchone()
                    if ateam:
                        target = next((r for r in teams if r["team_name"].strip().casefold() == ateam["team"].strip().casefold()), None)
            finally:
                auc_conn.close()
        if not target:
            await update.effective_message.reply_text(f"Team code {esc(code)} was not found in the active tournament.")
            return
        if "forfeited" in target.keys() and target["forfeited"]:
            await update.effective_message.reply_text("This team has already forfeited.")
            return
        # Resolve the public auction team code for the announcement caption.
        team_name = target["team_name"]
        team_code = ""
        auc_conn = _auction_db()
        try:
            auc = auc_conn.execute("SELECT auction_id FROM auctions WHERE chat_id=? ORDER BY auction_id DESC LIMIT 1", (update.effective_chat.id,)).fetchone()
            if auc:
                ateam = auc_conn.execute("SELECT team_code FROM auction_teams WHERE auction_id=? AND lower(team)=lower(?)", (auc["auction_id"], team_name)).fetchone()
                if ateam:
                    team_code = (ateam["team_code"] or "").strip().upper()
        finally:
            auc_conn.close()
    finally:
        conn.close()
    display_team = f"{team_name} ({team_code})" if team_code else team_name
    key = f"forfeit_pending:{update.effective_chat.id}:{update.effective_user.id}"
    context.application.bot_data[key] = {"tournament_id": tour["tournament_id"], "team_name": team_name, "team_code": team_code, "display_team": display_team, "chat_id": update.effective_chat.id}
    keyboard = InlineKeyboardMarkup([[InlineKeyboardButton("⛔ CONFIRM FORFEIT", callback_data="tourforfeit:confirm"),
                                      InlineKeyboardButton("❌ CANCEL", callback_data="tourforfeit:cancel")]])
    await update.effective_message.reply_text(
        f"⚠️ <b>CONFIRM TEAM FORFEIT</b>\n\nAre you sure you want to forfeit <b>{esc(display_team)}</b>?\n\n"
        "This will award every remaining fixture to its opponent, cancel scheduled kickoffs, and close pre-match setups.\n"
        "The squad will remain visible at the bottom of the points table.",
        parse_mode="HTML", reply_markup=keyboard
    )


async def forfeit_callback(update, context):
    q = update.callback_query
    if not _auction_admin(q.from_user.id):
        await q.answer("Owner/Sudo only.", show_alert=True)
        return
    key = f"forfeit_pending:{q.message.chat_id}:{q.from_user.id}"
    pending = context.application.bot_data.get(key)
    if not pending:
        await q.answer("This confirmation has expired. Run /forfeit again.", show_alert=True)
        return
    action = q.data.split(":", 1)[1]
    if action == "cancel":
        context.application.bot_data.pop(key, None)
        await q.answer("Forfeit cancelled.")
        await q.edit_message_text("❌ <b>FORFEIT CANCELLED</b>\nNo tournament changes were made.", parse_mode="HTML")
        return
    if action != "confirm":
        await q.answer("Invalid action.", show_alert=True)
        return
    team_name = pending["team_name"]
    tournament_id = int(pending["tournament_id"])
    conn = _stats_db()
    try:
        team_row = conn.execute("SELECT * FROM tournament_teams WHERE tournament_id=? AND lower(team_name)=lower(?)", (tournament_id, team_name)).fetchone()
        if not team_row:
            context.application.bot_data.pop(key, None)
            await q.answer("Team no longer exists.", show_alert=True)
            return
        conn.execute("UPDATE tournament_teams SET forfeited=1 WHERE tournament_id=? AND lower(team_name)=lower(?)", (tournament_id, team_name))
        fixtures = conn.execute(
            "SELECT * FROM tournament_fixtures WHERE tournament_id=? AND (lower(team1)=lower(?) OR lower(team2)=lower(?)) AND status!='completed' ORDER BY fixture_id",
            (tournament_id, team_name, team_name)
        ).fetchall()
        live_count = sum(1 for f in fixtures if f["status"] == "live")
        scheduled_count = sum(1 for f in fixtures if f["status"] == "scheduled")
        setup_count = sum(1 for f in fixtures if f["status"] in ("ready", "setup") or f["ready1"] or f["ready2"])
        walkover_count = len(fixtures)
        venue_chats = set()
        for f in fixtures:
            opponent = f["team2"] if f["team1"].casefold() == team_name.casefold() else f["team1"]
            conn.execute(
                "UPDATE tournament_fixtures SET status='completed',winner=?,result='Walkover - Forfeit',ready1=0,ready2=0,xi1='[]',xi2='[]',toss_winner=NULL,toss_choice=NULL WHERE fixture_id=?",
                (opponent, f["fixture_id"])
            )
            venue_chats.add(f["venue_chat_id"])
        conn.commit()
    finally:
        conn.close()
    # Close any in-memory tournament match in affected venues and remove fixture setup jobs.
    for f in fixtures:
        fid = int(f["fixture_id"])
        for job in context.job_queue.jobs():
            if job.name and (job.name in {f"tour-ready-{fid}", f"tour-toss-{fid}", f"tour-xi-{fid}"} or job.name.startswith(f"tour-fixture-{fid}")):
                job.schedule_removal()
        tm = TEAM_MATCHES.get(f["venue_chat_id"])
        if tm and getattr(tm, "code", "") == f"tour-{fid}":
            cancel_match_jobs(context, f["venue_chat_id"])
            tm.phase = "finished"
            tm.turn_id += 1
            TEAM_MATCHES.pop(f["venue_chat_id"], None)
    context.application.bot_data.pop(key, None)
    await q.answer("Forfeit processed.")
    try:
        await q.delete_message()
    except Exception:
        pass
    display_team = pending.get("display_team", team_name)
    # Required two-message announcement + processing summary.
    await context.bot.send_message(
        pending["chat_id"],
        f"⛔ <b>{esc(display_team)}</b> has forfeited.\n\n"
        "The squad remains visible at the bottom of the points table. Every live, scheduled and unscheduled remaining fixture is now being awarded to its opponent.",
        parse_mode="HTML"
    )
    await context.bot.send_message(
        pending["chat_id"],
        f"⛔ <b>FORFEIT PROCESSING COMPLETE</b>\n\n"
        f"Team: {esc(display_team)}\n"
        f"🏏 Live matches awarded: {live_count}\n"
        f"🏆 Remaining fixture walkovers: {walkover_count - live_count}\n"
        f"🗓️ Scheduled kickoffs cancelled: {scheduled_count}\n"
        f"🧩 Pre-match setups closed: {setup_count}",
        parse_mode="HTML"
    )


async def _tournament_finish_walkover(context, fixture, reason, ready_status=None):
    """Finish a fixture as a walkover (or double walkover) and announce it."""
    fid = int(fixture["fixture_id"])
    team1, team2 = fixture["team1"], fixture["team2"]
    if ready_status is None:
        # Infer which side completed the current stage from XI/toss state.
        if reason == "toss":
            side1 = side2 = False
        else:
            side1 = bool(json.loads(fixture["xi1"] or "[]"))
            side2 = bool(json.loads(fixture["xi2"] or "[]"))
    else:
        side1, side2 = ready_status

    conn = _stats_db()
    try:
        current = conn.execute("SELECT * FROM tournament_fixtures WHERE fixture_id=?", (fid,)).fetchone()
        if not current or current["status"] == "completed":
            return
        if side1 and not side2:
            winner, loser = team1, team2
            result = "Walkover"
            caption = (
                "🏆 <b>WALKOVER VICTORY!</b>\n\n"
                f"⚔️ {esc(team1)} vs {esc(team2)}\n"
                f"✅ {esc(team1)} — {'READY confirmed' if reason == 'ready' else 'completed the required step'}.\n"
                f"❌ {esc(team2)} — {'READY not confirmed' if reason == 'ready' else 'deadline missed'}.\n\n"
                f"⏰ 10-minute {reason.upper()} deadline expired.\n"
                f"🏆 {esc(team1)} wins by WALKOVER!\n"
                f"❌ {esc(team2)} — Walkover Loss.\n\n"
                f"📢 Match awarded to {esc(team1)}."
            )
        elif side2 and not side1:
            winner, loser = team2, team1
            result = "Walkover"
            caption = (
                "🏆 <b>WALKOVER VICTORY!</b>\n\n"
                f"⚔️ {esc(team1)} vs {esc(team2)}\n"
                f"❌ {esc(team1)} — {'READY not confirmed' if reason == 'ready' else 'deadline missed'}.\n"
                f"✅ {esc(team2)} — {'READY confirmed' if reason == 'ready' else 'completed the required step'}.\n\n"
                f"⏰ 10-minute {reason.upper()} deadline expired.\n"
                f"🏆 {esc(team2)} wins by WALKOVER!\n"
                f"❌ {esc(team1)} — Walkover Loss.\n\n"
                f"📢 Match awarded to {esc(team2)}."
            )
        else:
            winner = None
            result = "Double Walkover"
            caption = (
                "🏳️ <b>DOUBLE WALKOVER!</b>\n\n"
                f"⚔️ {esc(team1)} vs {esc(team2)}\n\n"
                f"❌ {esc(team1)} — {'READY not confirmed' if reason == 'ready' else 'deadline not completed'}.\n"
                f"❌ {esc(team2)} — {'READY not confirmed' if reason == 'ready' else 'deadline not completed'}.\n\n"
                f"⏰ 10-minute {reason.upper()} deadline expired.\n\n"
                "📢 Both teams have been awarded a WALKOVER LOSS.\n\n"
                "🏏 Match Cancelled."
            )
        conn.execute("UPDATE tournament_fixtures SET status='completed',winner=?,result=? WHERE fixture_id=?",
                     (winner, result, fid))
        conn.commit()
        remaining = conn.execute("SELECT COUNT(*) FROM tournament_fixtures WHERE tournament_id=? AND status!='completed'", (fixture["tournament_id"],)).fetchone()[0]
        tour = conn.execute("SELECT awards_scheduled FROM tournaments WHERE tournament_id=?", (fixture["tournament_id"],)).fetchone()
        if remaining == 0 and tour and not tour[0]:
            conn.execute("UPDATE tournaments SET awards_scheduled=1 WHERE tournament_id=?", (fixture["tournament_id"],))
            conn.commit()
            context.job_queue.run_once(tournament_final_awards_job, 5,
                data={"tournament_id": fixture["tournament_id"]}, name=f"tour-awards-{fixture['tournament_id']}")
    finally:
        conn.close()
    for job in context.job_queue.jobs():
        if job.name in {f"tour-ready-{fid}", f"tour-toss-{fid}", f"tour-xi-{fid}"}:
            job.schedule_removal()
    await context.bot.send_message(fixture["venue_chat_id"], caption, parse_mode="HTML")


async def tournament_toss_timeout(context):
    fid = int(context.job.data["fixture_id"])
    conn = _stats_db()
    try:
        f = conn.execute("SELECT * FROM tournament_fixtures WHERE fixture_id=?", (fid,)).fetchone()
    finally:
        conn.close()
    if not f or f["status"] == "completed" or f["toss_choice"]:
        return
    winner = f["toss_winner"]
    if not winner:
        return
    loser = f["team2"] if winner == f["team1"] else f["team1"]
    await _tournament_finish_walkover(context, f, "toss", (winner == f["team2"], winner == f["team1"]))


async def tournament_xi_timeout(context):
    fid = int(context.job.data["fixture_id"])
    conn = _stats_db()
    try:
        f = conn.execute("SELECT * FROM tournament_fixtures WHERE fixture_id=?", (fid,)).fetchone()
    finally:
        conn.close()
    if not f or f["status"] == "completed" or (f["xi1"] != "[]" and f["xi2"] != "[]"):
        return
    await _tournament_finish_walkover(context, f, "playing XI")


async def tournament_ready_timeout(context):
    fid = int(context.job.data["fixture_id"])
    conn = _stats_db()
    try:
        f = conn.execute("SELECT * FROM tournament_fixtures WHERE fixture_id=?", (fid,)).fetchone()
    finally:
        conn.close()
    if not f or f["status"] == "completed" or (f["ready1"] and f["ready2"]):
        return
    await _tournament_finish_walkover(context, f, "ready", (bool(f["ready1"]), bool(f["ready2"])))


def build_app():
    app = Application.builder().token(BOT_TOKEN).defaults(
        Defaults(parse_mode="HTML")
    ).build()

    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("help", help_cmd))
    app.add_handler(CommandHandler("ping", ping))
    app.add_handler(CommandHandler("broadcast", broadcast_cmd))
    app.add_handler(CommandHandler("makdaforce", makdaforce_cmd))
    app.add_handler(CommandHandler("rmsudo", rmsudo_cmd))
    app.add_handler(CommandHandler("sudolist", sudolist_cmd))
    app.add_handler(CommandHandler("cbroadcast", cbroadcast_cmd))
    app.add_handler(CommandHandler("startcricket", startcricket))
    app.add_handler(CommandHandler("1v1", onevone))
    app.add_handler(CommandHandler("joina", joina))
    app.add_handler(CommandHandler("joinb", joinb))
    app.add_handler(CommandHandler("teamstart", teamstart))
    app.add_handler(CommandHandler("startmatch", teamstart))
    app.add_handler(CommandHandler("score", team_score_command))
    app.add_handler(CommandHandler("changeovers", team_changeovers))
    app.add_handler(CommandHandler("changeover", team_changeovers))
    app.add_handler(CommandHandler("changecap", changecap))
    app.add_handler(CommandHandler("changevc", changevc))
    app.add_handler(CommandHandler("changehost", changehost))
    app.add_handler(CommandHandler("add", team_add))
    app.add_handler(CommandHandler("remove", team_remove))
    app.add_handler(CommandHandler("joinsolo", joinsolo))
    app.add_handler(CommandHandler("join", join_command))
    app.add_handler(CommandHandler("leavesolo", leavesolo))
    app.add_handler(CommandHandler("addsolo", addsolo))
    app.add_handler(CommandHandler("teams", teams))
    app.add_handler(CommandHandler("forcestart", forcestart))
    app.add_handler(CommandHandler("rejoin", rejoin))
    app.add_handler(CommandHandler("scoreboard", scoreboard))
    app.add_handler(CommandHandler("mystats", mystats_cmd))
    app.add_handler(CommandHandler("stats", stats_cmd))
    app.add_handler(CommandHandler("setcoins", setcoins_cmd))
    app.add_handler(CommandHandler("resetcoins", resetcoins_cmd))
    app.add_handler(CommandHandler("batting", batting))
    app.add_handler(CommandHandler("bowling", bowling))
    app.add_handler(CommandHandler("setmedia", setmedia))
    app.add_handler(CommandHandler("settestmedia", settestmedia))
    app.add_handler(CommandHandler("setpotmdefault", setpotmdefault))
    app.add_handler(CommandHandler("delpotmdefault", delpotmdefault))
    app.add_handler(CommandHandler("deletemedia", deletemedia))
    app.add_handler(CommandHandler("medialists", medialists))
    app.add_handler(CommandHandler("checkmedia", checkmedia))
    app.add_handler(CommandHandler("media", media))
    app.add_handler(CommandHandler("endmatch", endmatch))
    app.add_handler(CommandHandler("rebat", rebat_cmd))
    app.add_handler(CommandHandler("shift", shift_cmd))

    app.add_handler(CommandHandler("setupauction", setupauction_cmd))
    app.add_handler(CommandHandler("active", active_cmd))
    app.add_handler(CommandHandler("auctionset", auctionset_cmd))
    app.add_handler(CommandHandler("auctionsets", auctionsets_cmd))
    app.add_handler(CommandHandler("setorder", setorder_cmd))
    app.add_handler(CommandHandler("addauccap", addauccap_cmd))
    app.add_handler(CommandHandler("addaucvc", addaucvc_cmd))
    app.add_handler(CommandHandler("rmauccap", rmauccap_cmd))
    app.add_handler(CommandHandler("rmaucvc", rmaucvc_cmd))
    app.add_handler(CommandHandler("retain", retain_cmd))
    app.add_handler(CommandHandler("rmretain", rmretain_cmd))
    app.add_handler(CommandHandler("addauc", addauc_cmd))
    app.add_handler(CommandHandler("rmauc", rmauc_cmd))
    app.add_handler(CommandHandler("mycard", mycard_cmd))
    app.add_handler(CommandHandler("mysquad", mysquad_cmd))
    app.add_handler(CommandHandler("purse", purse_cmd))
    app.add_handler(CommandHandler("rmsold", rmsold_cmd))
    app.add_handler(CommandHandler("register", register_auction_player_cmd))
    app.add_handler(CommandHandler("aucset", aucset_cmd))
    app.add_handler(CommandHandler("setbase", setbaseprice_cmd))
    app.add_handler(CommandHandler("setbaseprice", setbaseprice_cmd))
    app.add_handler(CommandHandler("setpurse", setpurse_cmd))
    app.add_handler(CommandHandler("changepurse", changepurse_cmd))
    app.add_handler(CommandHandler("endauction", endauction_cmd))
    app.add_handler(CommandHandler("startauc", startauc_cmd))
    app.add_handler(CommandHandler("pause", pause_cmd))
    app.add_handler(CommandHandler("resume", resume_cmd))
    app.add_handler(CommandHandler("skipplayer", skipplayer_cmd))
    app.add_handler(CommandHandler("startunsoldround", startunsoldround_cmd))
    app.add_handler(CommandHandler("bid", bid_cmd))
    app.add_handler(CommandHandler("addbidder", addbidder_cmd))
    app.add_handler(CommandHandler("addplayer", addplayer_cmd))
    app.add_handler(CommandHandler("rmplayer", rmplayer_cmd))
    app.add_handler(CommandHandler("changeauccap", changeauccap_cmd))
    app.add_handler(CommandHandler("changeaucvcap", changeaucvcap_cmd))
    app.add_handler(CommandHandler("trade", trade_cmd))
    app.add_handler(CommandHandler("squad", squad_cmd))
    app.add_handler(CommandHandler("addteamlogo", addteamlogo_cmd))
    app.add_handler(CommandHandler("setplaying", setplaying_cmd))
    app.add_handler(CommandHandler("setvenue", setvenue_cmd))
    app.add_handler(CommandHandler("addvenue", addvenue_cmd))
    app.add_handler(CommandHandler("removevenue", removevenue_cmd))
    app.add_handler(CommandHandler("listvenues", listvenues_cmd))
    app.add_handler(CommandHandler("setcaptain", setcaptain_cmd))
    app.add_handler(CommandHandler("setvicecaptain", setvicecaptain_cmd))
    app.add_handler(CommandHandler("addfixture", addfixture_cmd))
    app.add_handler(CommandHandler("addfixtures", addfixtures_cmd))
    app.add_handler(CommandHandler("editfixture", editfixture_cmd))
    app.add_handler(CommandHandler("fixtures", fixtures_cmd))
    app.add_handler(CommandHandler("demotournament", demotournament_cmd))
    app.add_handler(CommandHandler("ready", ready_cmd))
    app.add_handler(CommandHandler("xi", xi_cmd))
    app.add_handler(CommandHandler("tournament", tournament_cmd))
    app.add_handler(CommandHandler("tourstats", tourstats_cmd))
    app.add_handler(CommandHandler("mytourstats", mytourstats_cmd))
    app.add_handler(CommandHandler("forfeit", forfeit_cmd))
    app.add_handler(CommandHandler("endtournament", endtournament_cmd))
    app.add_handler(MessageHandler((filters.TEXT | filters.PHOTO | filters.VIDEO | filters.ANIMATION | filters.Sticker.ALL) & ~filters.COMMAND, broadcast_wizard_message), group=-1)
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, text_number_handler))
    app.add_handler(MessageHandler(filters.ALL, registry_tracker), group=1)

    app.add_handler(CallbackQueryHandler(auction_wizard_callback, pattern=r"^aucflow:"))
    app.add_handler(CallbackQueryHandler(tourready_callback, pattern=r"^tourready:"))
    app.add_handler(CallbackQueryHandler(tourcall_callback, pattern=r"^tourcall:"))
    app.add_handler(CallbackQueryHandler(tourchoice_callback, pattern=r"^tourchoice:"))
    app.add_handler(CallbackQueryHandler(tourboard_callback, pattern=r"^tourboard:"))
    app.add_handler(CallbackQueryHandler(forfeit_callback, pattern=r"^tourforfeit:"))
    app.add_handler(CallbackQueryHandler(endtournament_callback, pattern=r"^endtournament:"))
    app.add_handler(CallbackQueryHandler(mysquadview_callback, pattern=r"^mysquadview:"))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, auction_wizard_text), group=-2)
    app.add_handler(CallbackQueryHandler(auction_pool_callback, pattern=r"^auctionpool:"))
    app.add_handler(CallbackQueryHandler(auction_trade_callback, pattern=r"^auctrade:"))
    app.add_handler(CallbackQueryHandler(endauction_callback, pattern=r"^auctionend:"))
    app.add_handler(CallbackQueryHandler(auction_command_callback, pattern=r"^auction:"))
    app.add_handler(CallbackQueryHandler(help_callback, pattern=r"^help:"))
    app.add_handler(CallbackQueryHandler(broadcast_callback, pattern=r"^bcast:"))
    app.add_handler(CallbackQueryHandler(mode_callback, pattern=r"^mode:"))
    app.add_handler(CallbackQueryHandler(team_mode_callback, pattern=r"^teammode:"))
    app.add_handler(CallbackQueryHandler(onevone_callback, pattern=r"^onevone:"))
    app.add_handler(CallbackQueryHandler(team_host_callback, pattern=r"^teamhost:(claim|menu)(:.*)?$"))
    app.add_handler(CallbackQueryHandler(team_create_callback, pattern=r"^teamhost:create:"))
    app.add_handler(CallbackQueryHandler(team_overs_callback, pattern=r"^teamovers:"))
    app.add_handler(CallbackQueryHandler(team_captain_callback, pattern=r"^teamcap:"))
    app.add_handler(CallbackQueryHandler(team_call_callback, pattern=r"^teamcall:"))
    app.add_handler(CallbackQueryHandler(team_choice_callback, pattern=r"^teamchoice:"))
    app.add_handler(CallbackQueryHandler(team_delivery_callback, pattern=r"^teamdelivery:"))
    app.add_handler(CallbackQueryHandler(team_shot_callback, pattern=r"^teamshot:"))
    app.add_handler(CallbackQueryHandler(team_refresh_callback, pattern=r"^teamrefresh:"))
    app.add_handler(CallbackQueryHandler(spell_callback, pattern=r"^spell:"))
    app.add_handler(CallbackQueryHandler(bowl_callback, pattern=r"^bowl:"))
    app.add_handler(CallbackQueryHandler(bat_callback, pattern=r"^bat:"))
    app.add_handler(CallbackQueryHandler(join_request_callback, pattern=r"^(joinaccept|joindeny):"))
    app.add_handler(CallbackQueryHandler(endmatch_callback, pattern=r"^endmatch:"))
    app.add_handler(CallbackQueryHandler(team_end_callback, pattern=r"^teamend:"))
    app.add_handler(CallbackQueryHandler(rebat_callback, pattern=r"^rebat:"))
    app.add_error_handler(error_handler)
    return app

async def miniapp_health(request):
    return web.Response(text="Spidey Cricket Bot Mini App server is online.", content_type="text/plain")


async def miniapp_home(request):
    return web.Response(
        text="""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="theme-color" content="#101014">
<title>Spidey Cricket</title>
<style>
*{box-sizing:border-box}
:root{--bg:#101014;--card:#1c1c24;--red:#f04455;--muted:#aaa}
body{margin:0;background:var(--bg);color:white;font-family:Arial,sans-serif;padding-bottom:85px}
header{padding:25px 20px;background:linear-gradient(135deg,#270710,#a50e29);border-radius:0 0 25px 25px}
header h1{margin:0;font-size:25px}
header p{margin:8px 0 0;color:#e6cbd0}
main{padding:18px;max-width:650px;margin:auto}
.card{background:var(--card);border:1px solid #39232c;border-radius:17px;padding:18px;margin-bottom:15px}
.welcome{font-size:20px;font-weight:bold}
.muted{color:var(--muted);font-size:13px}
.section{font-size:17px;margin:5px 0 13px}
.statgrid{display:grid;grid-template-columns:1fr 1fr;gap:10px}
.stat{background:#29212a;padding:15px;border-radius:13px}
.stat b{display:block;font-size:20px;color:#ff6578;margin-top:7px}
button{border:0;border-radius:12px;padding:12px;background:linear-gradient(110deg,#a50e29,#f04455);color:white;font-weight:bold}
nav{position:fixed;bottom:0;left:0;right:0;background:#19191f;border-top:1px solid #38303a;display:flex;justify-content:space-around;padding:12px 3px calc(12px + env(safe-area-inset-bottom));z-index:5}
nav button{background:transparent;color:#999;padding:7px 4px;font-size:12px;flex:1}
nav button.active{color:#ff526b;background:#32151e}
.page{display:none}.page.active{display:block}
.themebtn{width:100%;margin:5px 0;text-align:left}
</style>
</head>
<body>
<header>
<h1>🕷 Spidey Cricket</h1>
<p>Your cricket universe • Play. Compete. Dominate.</p>
</header>
<main>
<section id="home" class="page active">
<div class="card">
<div class="welcome">🏏 Welcome to Spidey Cricket!</div>
<p class="muted">Your cricket journey starts here.</p>
</div>
<div class="card">
<h3 class="section">⚡ Your Dashboard</h3>
<div class="statgrid">
<div class="stat">🏆 Matches<b>--</b></div>
<div class="stat">🥇 Wins<b>--</b></div>
<div class="stat">⭐ Level<b>--</b></div>
<div class="stat">💵 Cash<b>--</b></div>
</div>
<p class="muted">Connect your Telegram account to load your stats.</p>
</div>
<div class="card">
<h3 class="section">🔥 Quick Access</h3>
<button onclick="showPage('rank')">🏆 View Rankings</button>
<button onclick="showPage('live')" style="margin-left:5px">🔴 Live Matches</button>
</div>
</section>

<section id="rank" class="page">
<div class="card"><h2>🏆 Rankings</h2><p class="muted">Player leaderboards will appear here.</p></div>
</section>

<section id="live" class="page">
<div class="card"><h2>🔴 Live Cricket</h2><p class="muted">Live matches and auctions will appear here.</p></div>
</section>

<section id="me" class="page">
<div class="card"><h2>👤 My Profile</h2><p class="muted">Your player profile and career stats will appear here.</p></div>
</section>

<section id="settings" class="page">
<div class="card">
<h2>⚙ Settings</h2>
<p class="muted">Choose your app theme.</p>
<div id="themes"></div>
</div>
</section>
</main>

<nav>
<button class="active" onclick="showPage('home',this)">⌂<br>Home</button>
<button onclick="showPage('rank',this)">🏆<br>Rank</button>
<button onclick="showPage('live',this)">🔴<br>Live</button>
<button onclick="showPage('me',this)">👤<br>Me</button>
<button onclick="showPage('settings',this)">⚙<br>Settings</button>
</nav>

<script>
function showPage(id,btn){
 document.querySelectorAll('.page').forEach(p=>p.classList.remove('active'));
 document.getElementById(id).classList.add('active');
 document.querySelectorAll('nav button').forEach(b=>b.classList.remove('active'));
 if(btn)btn.classList.add('active');
 else document.querySelectorAll('nav button')[['home','rank','live','me','settings'].indexOf(id)].classList.add('active');
}
const themes=[
['Spider Red','#101014','#1c1c24','#f04455'],
['Ocean Blue','#081521','#142a3b','#35a9ff'],
['Royal Gold','#17130a','#292315','#e6b94d'],
['Emerald','#091810','#17291e','#42d98b'],
['Galaxy Purple','#130d20','#261a36','#ae78ff'],
['Cyber Cyan','#081719','#14292b','#42e5ed'],
['Neon Green','#10180b','#202b17','#a6e64e'],
['Blood Red','#18090b','#301419','#ff334f'],
['Rose Pink','#1b1017','#30202a','#ff75b5'],
['Arctic','#101a25','#1d2b39','#8bd8ff'],
['Classic White','#f2f2f2','#ffffff','#d62945'],
['Sky Blue','#eaf5ff','#ffffff','#238be5'],
['Royal Gold Light','#fff8e8','#ffffff','#bd8b20'],
['Mint Green','#eafff2','#ffffff','#159b65'],
['Lavender','#f3edff','#ffffff','#8755ce'],
['Rose Pink Light','#fff0f5','#ffffff','#d94b83'],
['Sunset Orange','#fff1e8','#ffffff','#e87535'],
['Aqua','#e8fbfb','#ffffff','#159eaa'],
['Coral','#fff0ed','#ffffff','#e65c50'],
['Silver','#eeeeef','#ffffff','#606875']
];
const holder=document.getElementById('themes');
themes.forEach(t=>{
 const b=document.createElement('button');
 b.className='themebtn';
 b.textContent='🎨 '+t[0];
 b.onclick=()=>{
 document.documentElement.style.setProperty('--bg',t[1]);
 document.documentElement.style.setProperty('--card',t[2]);
 document.documentElement.style.setProperty('--red',t[3]);
 document.body.style.background=t[1];
 document.body.style.color=t[1].startsWith('#f')||t[1].startsWith('#e')?'#222':'white';
 document.querySelectorAll('.card').forEach(c=>c.style.borderColor=t[3]);
 localStorage.setItem('spidey_theme',JSON.stringify(t));
 };
 holder.appendChild(b);
});
try{
 const t=JSON.parse(localStorage.getItem('spidey_theme'));
 if(t){
 document.documentElement.style.setProperty('--bg',t[1]);
 document.documentElement.style.setProperty('--card',t[2]);
 document.documentElement.style.setProperty('--red',t[3]);
 document.body.style.background=t[1];
 }
}catch(e){}
</script>
</body>
</html>""",
        content_type="text/html",
    )


async def run_bot():
    app = build_app()
    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except (NotImplementedError, RuntimeError):
            pass

    # Run the Mini App HTTP server alongside the existing Telegram polling bot.
    server_port = int(os.getenv("SERVER_PORT", os.getenv("PORT", "8080")))
    web_app = web.Application()
    web_app.router.add_get("/", miniapp_home)
    web_app.router.add_get("/health", miniapp_health)
    web_runner = web.AppRunner(web_app)

    log.info("Spidey Cricket Bot starting")
    await web_runner.setup()
    site = web.TCPSite(web_runner, host="0.0.0.0", port=server_port)
    await site.start()
    log.info("Mini App HTTP server listening on 0.0.0.0:%s", server_port)

    await app.initialize()
    await app.start()
    if app.job_queue:
        app.job_queue.run_repeating(tournament_scheduler_job, interval=30, first=5, name="tournament-scheduler")
    await app.updater.start_polling(allowed_updates=Update.ALL_TYPES)
    try:
        await stop_event.wait()
    finally:
        await app.updater.stop()
        await app.stop()
        await app.shutdown()
        await web_runner.cleanup()

def main():
    if not BOT_TOKEN:
        raise SystemExit("BOT_TOKEN is missing. Add it to your hosting environment variables.")
    asyncio.run(run_bot())

if __name__ == "__main__":
    main()
