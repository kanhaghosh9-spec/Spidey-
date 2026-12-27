import os
import json
import html
import random
import logging
import asyncio
import signal
import io
from dataclasses import dataclass, field
from typing import Optional
from PIL import Image, ImageDraw, ImageFont

from dotenv import load_dotenv
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.constants import ChatType
from telegram.ext import (
    Application, CommandHandler, CallbackQueryHandler, MessageHandler,
    ContextTypes, filters, Defaults
)

load_dotenv()
BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
OWNER_ID = int(os.getenv("OWNER_ID", "0") or 0)
BOT_USERNAME = os.getenv("BOT_USERNAME", "").strip().lstrip("@")
MEDIA_FILE = "media_keys.json"

MEDIA_KEYS = [
    "solo", "runup", "stance", "1run", "2runs", "3runs",
    "4runs", "5runs", "6runs", "wicket", "new_batter"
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

def load_media():
    try:
        with open(MEDIA_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
            return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}

def save_media():
    with open(MEDIA_FILE, "w", encoding="utf-8") as f:
        json.dump(MEDIA, f, indent=2, ensure_ascii=False)

MEDIA = load_media()
MATCHES = {}          # group chat_id -> Match
PENDING_DM = {}       # user_id -> (chat_id, match_code, turn_id)
SUDOS = set()

@dataclass
class Player:
    user_id: int
    name: str
    username: Optional[str] = None
    runs: int = 0
    wickets: int = 0
    outs: int = 0
    balls_faced: int = 0
    recent_form: list = field(default_factory=list)
    batting_done: bool = False
    active: bool = True
    joined_order: int = 0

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
    overs_completed: int = 0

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
    return mention(player.user_id, player.name)

def chat_message_link(chat_id, message_id):
    raw = str(chat_id)
    if raw.startswith("-100"):
        return f"https://t.me/c/{raw[4:]}/{message_id}"
    return f"https://t.me/c/{raw.lstrip('-')}/{message_id}"

async def send_media(bot, chat_id, key, caption, reply_markup=None, reply_to_message_id=None):
    """Send the globally configured photo/video/GIF, or bold text fallback."""
    file_id = MEDIA.get(key)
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

def schedule_countdown(context, match, phase):
    """50 seconds total; reminders at 30, 15 and 5 seconds remaining."""
    chat_id = match.chat_id
    match.turn_id += 1
    token = match.turn_id
    for remaining in (30, 15, 5):
        context.job_queue.run_once(
            reminder_job,
            50 - remaining,
            data={"chat_id": chat_id, "token": token, "remaining": remaining, "phase": phase},
            name=f"spidey-{chat_id}-rem-{token}-{remaining}"
        )
    context.job_queue.run_once(
        timeout_job,
        50,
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

async def startcricket(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_chat.type not in (ChatType.GROUP, ChatType.SUPERGROUP):
        await update.message.reply_text("<b>/startcricket works only in a group.</b>", parse_mode="HTML")
        return
    chat_id = update.effective_chat.id
    old = MATCHES.get(chat_id)
    if old and old.phase != "finished":
        await update.message.reply_text("<b>A match is already active in this group.</b>", parse_mode="HTML")
        return
    user = update.effective_user
    keyboard = [[
        InlineKeyboardButton("🏏 3 BALL SPELL", callback_data=f"spell:3:{user.id}"),
        InlineKeyboardButton("🏏 6 BALL SPELL", callback_data=f"spell:6:{user.id}")
    ]]
    await update.message.reply_text(
        "🏏 <b>SPIDEY CRICKET BOT • SOLO MATCH SETUP</b>\n\n"
        "🎯 <b>Choose over length:</b>",
        reply_markup=InlineKeyboardMarkup(keyboard), parse_mode="HTML"
    )

async def spell_callback(update, context):
    query = update.callback_query
    await query.answer()
    if query.message.chat.type not in (ChatType.GROUP, ChatType.SUPERGROUP):
        return
    chat_id = query.message.chat_id
    old = MATCHES.get(chat_id)
    if old and old.phase != "finished":
        await query.answer("A match is already active.", show_alert=True)
        return
    _, spell_value, host_id_value = query.data.split(":")
    spell = int(spell_value)
    if query.from_user.id != int(host_id_value):
        await query.answer("Only the person who started setup can choose the spell.", show_alert=True)
        return
    user = query.from_user
    match = Match(
        chat_id=chat_id, host_id=user.id, host_name=user.full_name,
        spell_balls=spell, code=f"{chat_id}-{user.id}-{query.message.message_id}"
    )
    MATCHES[chat_id] = match
    await query.edit_message_text(
        f"🏏 <b>SOLO QUEUE IS OPEN!</b>\n\n"
        f"⏱️ Players have <b>50 seconds</b> to join.\n"
        f"Use /joinsolo to join and /leavesolo to leave.\n"
        f"Host can use /forcestart to begin early.\n\n"
        f"📋 Use /teams to check the lineup.",
        parse_mode="HTML"
    )
    schedule_countdown(context, match, "joining")

async def joinsolo(update, context):
    match = get_match(update)
    user = update.effective_user
    if not match or match.phase != "joining":
        if match and match.phase == "live":
            await create_join_request(update, context, match, rejoin=False)
        else:
            await update.message.reply_text("<b>There is no open SOLO queue.</b>", parse_mode="HTML")
        return
    if user.id in match.players:
        await update.message.reply_text("<b>You are already in the SOLO queue.</b>", parse_mode="HTML")
        return
    match.players[user.id] = Player(
        user_id=user.id, name=user.full_name, username=user.username,
        joined_order=len(match.players) + 1
    )
    total = len(match.players)
    await update.message.reply_text(
        f"🏏 <b>{mention(user.id, user.full_name)} just joined SOLO! Total Players: {total}</b>",
        parse_mode="HTML"
    )

async def leavesolo(update, context):
    match = get_match(update)
    uid = update.effective_user.id
    if not match or match.phase != "joining" or uid not in match.players:
        await update.message.reply_text("<b>You are not in an open SOLO queue.</b>", parse_mode="HTML")
        return
    match.players.pop(uid, None)
    await update.message.reply_text("<b>👋 You left the SOLO queue.</b>", parse_mode="HTML")

async def teams(update, context):
    match = get_match(update)
    if not match:
        await update.message.reply_text("<b>No SOLO match found.</b>", parse_mode="HTML")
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
    cancel_match_jobs(context, match.chat_id)
    await start_match(match, context)

async def start_match(match, context):
    if match.phase != "joining":
        return
    if len(match.players) < 2:
        await context.bot.send_message(
            match.chat_id,
            "<b>At least 2 players are needed to start SOLO. The queue remains open; host can use /forcestart after more players join.</b>",
            parse_mode="HTML"
        )
        # Restart a fresh 50-second queue window.
        schedule_countdown(context, match, "joining")
        return
    match.phase = "live"
    roster = list(match.players.keys())
    match.batter_id = roster[0]
    match.bowler_id = roster[1]
    match.over_batter_id = match.batter_id
    match.over_bowler_id = match.bowler_id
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
        match.batter_id = next((uid for uid in eligible_batters if uid != match.bowler_id), None)
    if match.bowler_id not in match.players or not match.players[match.bowler_id].active:
        next_bowler = next((uid for uid in active_players if uid != match.batter_id), None)
        match.bowler_id = next_bowler
    if not match.batter_id or not match.bowler_id or match.batter_id == match.bowler_id:
        await finish_match(match, context)
        return

    batter = match.players[match.batter_id]
    bowler = match.players[match.bowler_id]
    match.delivery = None
    match.batter_prompt_id = None
    match.phase = "bowler"
    turn = schedule_countdown(context, match, "bowler")

    # Clear stale DM assignments and set current bowler.
    PENDING_DM[bowler.user_id] = (match.chat_id, match.code, turn)

    bot_link = "https://t.me/" + (BOT_USERNAME or "SpideyCricketBot")
    dm_button = InlineKeyboardMarkup([[InlineKeyboardButton("📩 OPEN BOT DM", url=bot_link)]])
    await send_media(
        context.bot, match.chat_id, "runup",
        "📡 <b>MATCH STATUS</b>\n\n"
        f"🏏 <b>On Strike: {esc(batter.name)} ({batter.runs} off {batter.balls_faced})</b>\n"
        f"🎯 <b>Bowling: {esc(bowler.name)} (Over: {match.overs_completed}.{len(match.over_ball_scores)})</b>\n\n"
        f"⚡ <b>{mention(bowler.user_id, bowler.name)}, your next delivery is waiting!</b>\n"
        "📩 <b>Head to your DM and make your move! 🥎</b>",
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
            f"⚠️ <b>{mention(bowler.user_id, bowler.name)}, please open the bot DM and press Start, then use /rejoin if needed.</b>",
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
    cancel_match_jobs(context, match.chat_id)
    match.delivery = number
    PENDING_DM.pop(query.from_user.id, None)
    # Keep delivery number private. Confirmation gets a dynamic link to the
    # actual group shot-selection message once that message has been posted.
    await ask_batter(match, context, bowler_confirmation=query.message)

async def ask_batter(match, context, bowler_confirmation=None):
    if match.phase != "bowler":
        return
    batter = match.players[match.batter_id]
    match.phase = "batter"
    schedule_countdown(context, match, "batter")
    prompt = await send_media(
        context.bot, match.chat_id, "stance",
        "🚨 <b>DELIVERY INCOMING! 🥎</b>\\n\\n"
        f"🏏 <b>{mention(batter.user_id, batter.name)}, you're on strike!</b>\\n"
        "🎯 <b>Pick your shot — send a number (1–6)!</b>"
    )
    match.batter_prompt_id = prompt.message_id if prompt else None

    if prompt:
        link = chat_message_link(match.chat_id, prompt.message_id)
        keyboard = InlineKeyboardMarkup([[
            InlineKeyboardButton("↩️ BACK TO GROUP", url=link)
        ]])
        confirmation = (
            "✅ <b>Ball Delivered!</b>\\n\\n"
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

async def resolve_ball(match, context, shot, shot_message=None):
    batter = match.players[match.batter_id]
    bowler = match.players[match.bowler_id]
    delivery = match.delivery
    match.balls_done += 1
    batter.balls_faced += 1
    if match.over_bowler_id is None:
        match.over_bowler_id = bowler.user_id
    if match.over_batter_id is None:
        match.over_batter_id = batter.user_id
    if shot == delivery:
        batter.outs += 1
        batter.batting_done = True
        bowler.wickets += 1
        match.over_wickets += 1
        match.over_ball_scores.append("W")
        wicket_text = (
            f"🏏 <b>Batter's Shot: {shot}</b>\n\n"
            f"{random.choice(WICKET_COMMENTARY)}\n"
            f"💥 <b>{player_mention(batter)} departs for {batter.runs} runs! Better luck next time! 😮</b>"
        )
        await send_media(context.bot, match.chat_id, "wicket", wicket_text,
                         reply_to_message_id=(shot_message.message_id if shot_message else None))
        # OUT ends only this batting turn. The player stays active and can bowl
        # after the current bowler becomes the next batter (important for 2-player matches).
        # Solo rule: the bowler who dismissed the batter becomes the next batter.
        eligible_batters = [p.user_id for p in match.players.values()
                            if p.active and not p.batting_done]
        # Prefer the current bowler as next batter; if they have already batted,
        # pass the strike to the next player who has not completed an innings.
        if not bowler.batting_done:
            match.batter_id = bowler.user_id
        else:
            match.batter_id = eligible_batters[0] if eligible_batters else None

        if match.batter_id is None:
            match.bowler_id = None
        else:
            next_bowler = next(
                (p.user_id for p in match.players.values()
                 if p.active and p.user_id != match.batter_id),
                None
            )
            match.bowler_id = next_bowler

        # Announce the incoming batter and attach the globally configured New_batter media.
        if match.batter_id is not None:
            new_batter = match.players[match.batter_id]
            new_batter_text = (
                f"🆕 <b>{esc(new_batter.name)} — NEW BATTER!</b>\n\n"
                f"🏏 {player_mention(new_batter)}, you're taking the crease!\n"
                f"⚡ You're on strike for the next delivery. Make it count! 🔥"
            )
            await send_media(context.bot, match.chat_id, "new_batter", new_batter_text)
    else:
        batter.runs += shot
        batter.recent_form.append(shot)
        batter.recent_form = batter.recent_form[-3:]
        match.over_runs += shot
        match.over_ball_scores.append(str(shot))
        key = f"{shot}run" if shot == 1 else f"{shot}runs"
        commentary = random.choice(RUN_COMMENTARY[shot])
        text = (
            f"🏏 <b>Batter hit: {shot}!</b>\n"
            f"💥 <b>{commentary}</b>\n\n"
            f"🏃 <b>Great shot! {player_mention(batter)}: {batter.runs} runs!</b>"
        )
        await send_media(context.bot, match.chat_id, key, text,
                         reply_to_message_id=(shot_message.message_id if shot_message else None))

    if match.batter_id is None or match.bowler_id is None:
        await finish_match(match, context)
        return

    # Selected 3/6-ball spell is the over length, not a match limit.
    if len(match.over_ball_scores) >= match.spell_balls:
        await send_over_summary(match, context)
        match.overs_completed += 1
        match.over_runs = 0
        match.over_wickets = 0
        match.over_ball_scores.clear()
        match.over_batter_id = match.batter_id
        match.over_bowler_id = match.bowler_id

    match.phase = "live"
    await begin_ball(match, context)

async def text_number_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.effective_message
    user = update.effective_user
    if not msg or not user or not (msg.text or "").strip():
        return
    raw = msg.text.strip()
    if not raw.isdigit() or not 1 <= int(raw) <= 6:
        return
    number = int(raw)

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

async def accept_delivery(match, context, user_id, number, source_message=None):
    if match.phase != "bowler" or user_id != match.bowler_id:
        return
    cancel_match_jobs(context, match.chat_id)
    match.delivery = number
    PENDING_DM.pop(user_id, None)
    if source_message:
        await source_message.reply_text(
            f"🥎 <b>Delivery selected: {number}. Sent to the group.</b>", parse_mode="HTML"
        )
    # Keep the bowler's delivery private until the batter submits a shot.
    await ask_batter(match, context)

async def handle_batter_timeout(match, context):
    batter = match.players.get(match.batter_id)
    if not batter:
        await finish_match(match, context)
        return
    batter.outs += 1
    batter.batting_done = True
    batter.balls_faced += 1
    match.balls_done += 1
    match.over_wickets += 1
    match.over_ball_scores.append("W")
    # A batting timeout ends the batting turn, not the player's participation.
    # Keep the player active so they can bowl after the current bowler bats.
    await context.bot.send_message(
        match.chat_id,
        f"⏰ <b>BATTER TIMEOUT! {player_mention(batter)} is OUT for not choosing a shot in time.</b>",
        parse_mode="HTML"
    )
    previous_bowler_id = match.bowler_id
    match.batter_id = previous_bowler_id if previous_bowler_id in match.players else None
    next_bowler = next(
        (p.user_id for p in match.players.values() if p.user_id != match.batter_id),
        None
    )
    match.bowler_id = next_bowler
    if not match.batter_id or not next_bowler:
        await finish_match(match, context)
        return
    match.phase = "live"
    await begin_ball(match, context)

async def handle_bowler_timeout(match, context):
    bowler = match.players.get(match.bowler_id)
    if not bowler:
        await finish_match(match, context)
        return
    PENDING_DM.pop(bowler.user_id, None)
    await context.bot.send_message(
        match.chat_id,
        f"⏰ <b>BOWLER TIMEOUT! {player_mention(bowler)}, your delivery time expired.</b>\n"
        "<b>The bowling turn will be reassigned.</b>",
        parse_mode="HTML"
    )
    alternatives = [
        p.user_id for p in match.players.values()
        if p.active and p.user_id not in (match.batter_id, bowler.user_id)
    ]
    # With only two players, keep the same bowler and give them a fresh turn.
    match.bowler_id = alternatives[0] if alternatives else bowler.user_id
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
        "🎮 <b>Host, a new player is waiting for approval.</b>"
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
    if not match or match.phase != "live":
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
        await query.edit_message_reply_markup(reply_markup=None)
        await query.message.reply_text("<b>❌ Join request denied by the host.</b>", parse_mode="HTML")
        return
    rejoining = bool(int(rest[0])) if rest else False
    player = match.players.get(user_id)
    if player and rejoining:
        player.active = True
    elif player is None:
        try:
            chat_member = await context.bot.get_chat_member(chat_id, user_id)
            user = chat_member.user
            match.players[user_id] = Player(
                user_id=user_id, name=user.full_name, username=user.username,
                joined_order=len(match.players)+1
            )
        except Exception:
            await query.message.reply_text("<b>Could not add this player. Ask them to send /joinsolo in the group.</b>", parse_mode="HTML")
            return
    else:
        await query.message.reply_text("<b>This player is already active.</b>", parse_mode="HTML")
        return
    await query.edit_message_reply_markup(reply_markup=None)
    await query.message.reply_text("<b>✅ Host accepted the request. Player added to the SOLO lineup.</b>", parse_mode="HTML")
    if match.phase == "live" and (match.batter_id is None or match.bowler_id is None):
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
    batter = match.players.get(match.over_batter_id) if match.over_batter_id else None
    if not bowler:
        bowler = match.players.get(match.bowler_id)
    if not batter:
        batter = match.players.get(match.batter_id)
    balls = match.over_ball_scores or []
    ball_text = " • ".join(str(x) for x in balls) if balls else "—"
    sr = (batter.runs / batter.balls_faced * 100) if batter and batter.balls_faced else 0.0
    bowler_name = player_mention(bowler) if bowler else "Unknown"
    batter_line = (
        f"🏏 {player_mention(batter)}: {batter.runs} ({batter.balls_faced}) • SR {sr:.1f}"
        if batter else "🏏 No batter data"
    )
    await context.bot.send_message(
        match.chat_id,
        "🏁 <b>OVER COMPLETED!</b>\n\n"
        f"🎾 {bowler_name} vs {player_mention(batter) if batter else '—'}\n\n"
        "📊 <b>OVER SCORECARD</b>\n"
        f"├ Bowler: {esc(bowler.name) if bowler else '—'}\n"
        f"├ Runs: {match.over_runs} R\n"
        f"├ Wickets: {match.over_wickets} W\n"
        f"└ Ball-by-Ball: [ {ball_text} ]\n\n"
        "👉🏻 <b>ON BATTING</b>\n"
        f"└ {batter_line}",
        parse_mode="HTML"
    )

def make_solo_scorecard(match):
    """Create a polished blue-theme final scorecard image with Pillow."""
    W, H = 1600, 1000
    bg = (12, 35, 78)          # Blue shade 15-inspired deep blue
    blue = (25, 83, 160)
    accent = (66, 156, 255)
    white = (255, 255, 255)
    pale = (225, 237, 252)
    img = Image.new("RGB", (W, H), bg)
    d = ImageDraw.Draw(img)
    try:
        bold = "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"
        regular = "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"
        f_brand = ImageFont.truetype(bold, 34)
        f_title = ImageFont.truetype(bold, 78)
        f_head = ImageFont.truetype(bold, 32)
        f_name = ImageFont.truetype(bold, 25)
        f_small = ImageFont.truetype(regular, 21)
        f_score = ImageFont.truetype(bold, 27)
    except OSError:
        f_brand = f_title = f_head = f_name = f_small = f_score = ImageFont.load_default()
    # Asymmetric panels; distinct from the supplied reference layout.
    d.rounded_rectangle((55, 55, 1545, 945), radius=42, fill=(17, 48, 101), outline=(75, 145, 225), width=3)
    d.rounded_rectangle((85, 85, 1515, 275), radius=30, fill=blue)
    d.text((125, 112), "♛  SPIDEY CRICKET BOT", font=f_brand, fill=white)
    d.text((125, 166), "MATCH SCORE", font=f_title, fill=white)
    players = sorted(match.players.values(), key=lambda p: (p.runs, p.wickets, -p.outs), reverse=True)
    winner = players[0] if players else None
    if winner:
        d.rounded_rectangle((1040, 115, 1460, 245), radius=24, fill=(235, 244, 255))
        d.text((1070, 132), "TOP PERFORMER", font=f_small, fill=blue)
        d.text((1070, 172), winner.name[:22], font=f_head, fill=bg)
    d.text((120, 320), "FINAL STANDINGS", font=f_head, fill=white)
    d.text((1160, 325), "RUNS (BALLS)   WKTS", font=f_small, fill=pale)
    y = 385
    max_runs = max([p.runs for p in players] + [1])
    for i, player in enumerate(players[:10], 1):
        d.rounded_rectangle((105, y-12, 1495, y+76), radius=18, fill=(238, 245, 255) if i == 1 else (27, 66, 126))
        fg = bg if i == 1 else white
        badge = (255, 194, 55) if i == 1 else accent
        d.rounded_rectangle((125, y+5, 178, y+58), radius=14, fill=badge)
        d.text((142, y+13), str(i), font=f_name, fill=bg)
        d.text((205, y+8), player.name[:27], font=f_name, fill=fg)
        bar_x, bar_y, bar_w = 650, y+25, 340
        d.rounded_rectangle((bar_x, bar_y, bar_x+bar_w, bar_y+18), radius=9, fill=(185, 205, 230) if i == 1 else (61, 96, 145))
        fill_w = max(8, int(bar_w * player.runs / max_runs))
        d.rounded_rectangle((bar_x, bar_y, bar_x+fill_w, bar_y+18), radius=9, fill=accent if i != 1 else (240, 177, 24))
        d.text((1040, y+10), f"{player.runs} ({player.balls_faced})", font=f_score, fill=fg)
        d.text((1320, y+13), str(player.wickets), font=f_score, fill=fg)
        y += 92
        if y > 850:
            break
    d.line((120, 875, 1480, 875), fill=(92, 139, 195), width=2)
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
        await send_over_summary(match, context)
        match.over_ball_scores.clear()
    for uid, pending in list(PENDING_DM.items()):
        if pending[0] == match.chat_id:
            PENDING_DM.pop(uid, None)
    await context.bot.send_message(
        match.chat_id,
        "🏁 <b>THE SOLO MATCH HAS ENDED!</b>\n\n"
        f"📊 <b>Total Balls Played: {match.balls_done}</b>",
        parse_mode="HTML"
    )
    await scoreboard_for_chat(match, context)
    try:
        scorecard = make_solo_scorecard(match)
        await context.bot.send_photo(
            match.chat_id, photo=scorecard,
            caption="🏆 <b>SOLO MATCH — FINAL SCORECARD</b>", parse_mode="HTML"
        )
    except Exception:
        log.exception("Could not generate/send Solo scorecard image")
    if match.pom_sent:
        return
    match.pom_sent = True
    players = list(match.players.values())
    if not players:
        return
    # Performance score: runs are primary; wickets add a meaningful bowling contribution.
    pom = max(players, key=lambda p: (p.runs + p.wickets * 20, p.runs, p.wickets))
    caption = (
        "🏆 <b>PLAYER OF THE MATCH</b> 🏆\n\n"
        f"🌟 <b>{player_mention(pom)} stole the show!</b>\n"
        f"🏏 <b>RUNS: {pom.runs}</b>\n"
        f"🥎 <b>WICKETS: {pom.wickets}</b>\n\n"
        "🔥 <b>An outstanding performance that made the difference!</b>"
    )
    try:
        photos = await context.bot.get_user_profile_photos(pom.user_id, limit=1)
        if photos.total_count:
            photo = photos.photos[0][-1]
            await context.bot.send_photo(
                match.chat_id, photo.file_id, caption=caption, parse_mode="HTML"
            )
        else:
            await context.bot.send_message(match.chat_id, caption, parse_mode="HTML")
    except Exception:
        log.exception("Could not send Player of the Match profile photo")
        await context.bot.send_message(match.chat_id, caption, parse_mode="HTML")

async def scoreboard_for_chat(match, context):
    players = sorted(match.players.values(), key=lambda p: (p.runs, p.wickets), reverse=True)
    lines = [
        f"<b>{i}.</b> {player_mention(p)} — <b>{p.runs} ({p.balls_faced}) balls, {p.wickets} wickets</b>"
        for i, p in enumerate(players, 1)
    ]
    await context.bot.send_message(
        match.chat_id, "📊 <b>FINAL SCOREBOARD</b>\n\n" + ("\n".join(lines) or "No players."),
        parse_mode="HTML"
    )

async def batting(update, context):
    await select_role(update, context, "batter")

async def bowling(update, context):
    await select_role(update, context, "bowler")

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

async def setmedia(update, context):
    if OWNER_ID and update.effective_user.id != OWNER_ID:
        await update.message.reply_text("<b>Only the bot owner can set global media.</b>", parse_mode="HTML")
        return
    if not context.args or context.args[0].lower() not in MEDIA_KEYS:
        await update.message.reply_text(
            "<b>Usage:</b> Reply to a photo/video/GIF with <code>/setmedia KEY</code>\n"
            "<b>Keys:</b> " + ", ".join(MEDIA_KEYS),
            parse_mode="HTML"
        )
        return
    replied = update.message.reply_to_message
    if not replied:
        await update.message.reply_text("<b>Reply to a photo, video or GIF with /setmedia KEY.</b>", parse_mode="HTML")
        return
    if replied.photo:
        item = {"kind": "photo", "file_id": replied.photo[-1].file_id}
    elif replied.video:
        item = {"kind": "video", "file_id": replied.video.file_id}
    elif replied.animation:
        item = {"kind": "animation", "file_id": replied.animation.file_id}
    else:
        await update.message.reply_text("<b>Supported media: photo, video and GIF.</b>", parse_mode="HTML")
        return
    key = context.args[0].lower()
    MEDIA[key] = item
    save_media()
    await update.message.reply_text(f"✅ <b>Global media saved for: {key}</b>", parse_mode="HTML")

async def media(update, context):
    rows = []
    for key in MEDIA_KEYS:
        rows.append(f"• <code>{key}</code> — {'✅ SET' if key in MEDIA else 'Not set'}")
    await update.message.reply_text("<b>GLOBAL MEDIA KEYS</b>\n\n" + "\n".join(rows), parse_mode="HTML")

async def start(update, context):
    await update.message.reply_text(
        "🏏 <b>Spidey Cricket Bot is ready!</b>\n"
        "Add me to a group and use /startcricket there.\n"
        "Players must open this bot and press Start before their bowling turn.",
        parse_mode="HTML"
    )

async def help_cmd(update, context):
    await update.message.reply_text(
        "<b>SPIDEY CRICKET — SOLO COMMANDS</b>\n\n"
        "/startcricket — Open Solo setup (group only)\n"
        "/joinsolo — Join the queue / request mid-match entry\n"
        "/leavesolo — Leave the open queue\n"
        "/teams — Check Solo lineup\n"
        "/forcestart — Host starts before queue timer ends\n"
        "/rejoin — Request host approval after bowler timeout\n"
        "/scoreboard — Check player scores\n"
        "/batting N — Host selects batter\n"
        "/bowling N — Host selects bowler\n"
        "/setmedia KEY — Set global media (owner)\n"
        "/media — Show media key status\n"
        "/endmatch or /Endmatch — End the match (host/owner)\n\n"
        "<b>Media keys:</b> " + ", ".join(MEDIA_KEYS),
        parse_mode="HTML"
    )

async def endmatch(update, context):
    match = get_match(update)
    if not match:
        await update.message.reply_text("<b>No match found.</b>", parse_mode="HTML")
        return
    if not is_host(match, update.effective_user.id):
        await update.message.reply_text("<b>Only the host can end this match.</b>", parse_mode="HTML")
        return
    await finish_match(match, context)

async def error_handler(update, context):
    log.exception("Unhandled Telegram update error", exc_info=context.error)

def build_app():
    app = Application.builder().token(BOT_TOKEN).defaults(
        Defaults(parse_mode="HTML")
    ).build()

    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("help", help_cmd))
    app.add_handler(CommandHandler("startcricket", startcricket))
    app.add_handler(CommandHandler("joinsolo", joinsolo))
    app.add_handler(CommandHandler("leavesolo", leavesolo))
    app.add_handler(CommandHandler("teams", teams))
    app.add_handler(CommandHandler("forcestart", forcestart))
    app.add_handler(CommandHandler("rejoin", rejoin))
    app.add_handler(CommandHandler("scoreboard", scoreboard))
    app.add_handler(CommandHandler("batting", batting))
    app.add_handler(CommandHandler("bowling", bowling))
    app.add_handler(CommandHandler("setmedia", setmedia))
    app.add_handler(CommandHandler("media", media))
    app.add_handler(CommandHandler("endmatch", endmatch))
    app.add_handler(MessageHandler(filters.Regex(r"(?i)^/Endmatch(?:@\w+)?(?:\s|$)"), endmatch), group=1)
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, text_number_handler))

    app.add_handler(CallbackQueryHandler(spell_callback, pattern=r"^spell:"))
    app.add_handler(CallbackQueryHandler(bowl_callback, pattern=r"^bowl:"))
    app.add_handler(CallbackQueryHandler(bat_callback, pattern=r"^bat:"))
    app.add_handler(CallbackQueryHandler(join_request_callback, pattern=r"^(joinaccept|joindeny):"))
    app.add_error_handler(error_handler)
    return app

async def run_bot():
    app = build_app()
    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except (NotImplementedError, RuntimeError):
            pass
    log.info("Spidey Cricket Bot starting")
    await app.initialize()
    await app.start()
    await app.updater.start_polling(allowed_updates=Update.ALL_TYPES)
    try:
        await stop_event.wait()
    finally:
        await app.updater.stop()
        await app.stop()
        await app.shutdown()

def main():
    if not BOT_TOKEN:
        raise SystemExit("BOT_TOKEN is missing. Add it to your hosting environment variables.")
    asyncio.run(run_bot())

if __name__ == "__main__":
    main()
