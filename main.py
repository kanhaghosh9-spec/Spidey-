import os, json, logging, secrets, string, asyncio, signal
from dataclasses import dataclass, field
from typing import Optional
from dotenv import load_dotenv
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (Application, CommandHandler, CallbackQueryHandler,
    MessageHandler, ContextTypes, filters)

load_dotenv()
TOKEN = os.getenv("BOT_TOKEN", "").strip()
OWNER_ID = int(os.getenv("OWNER_ID", "0") or 0)
BOT_USERNAME = os.getenv("BOT_USERNAME", "spideycricketbot").lstrip("@")
OVERS_PER_INNINGS = 6
MEDIA_FILE = "media_keys.json"
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("spidey-cricket")

MEDIA_KEYS = ["toss","batting_squad","bowling_squad","batter_entry","bowler_entry",
"batting_call","runup","dot_ball_video","one_video","two_video","three_video",
"four_video","five_video","six_video","wicket_video"]

def load_media():
    try:
        with open(MEDIA_FILE, "r", encoding="utf-8") as f: return json.load(f)
    except (OSError, json.JSONDecodeError): return {}
def save_media(data):
    with open(MEDIA_FILE, "w", encoding="utf-8") as f: json.dump(data, f, indent=2)

MEDIA = load_media()
MATCHES = {}          # chat_id -> Match
SUDOS = set()
DM_PENDING = {}       # user_id -> (chat_id, role, match_code)
@dataclass
class Player:
    id: int
    name: str
    runs: int = 0
    wickets: int = 0
    outs: int = 0
    last_choices: list = field(default_factory=list)
@dataclass
class Match:
    chat_id: int
    host_id: int
    host_name: str
    mode: str
    code: str = field(default_factory=lambda: secrets.token_hex(3))
    players: dict = field(default_factory=dict)
    team_a: list = field(default_factory=list)
    team_b: list = field(default_factory=list)
    captains: dict = field(default_factory=dict)
    toss_call: Optional[str] = None
    toss_choice: Optional[str] = None
    batting_team: str = "A"
    bowling_team: str = "B"
    innings: int = 1
    batting_order: list = field(default_factory=list)
    bowling_order: list = field(default_factory=list)
    batter_id: Optional[int] = None
    bowler_id: Optional[int] = None
    runs: int = 0
    wickets: int = 0
    balls: int = 0
    target: Optional[int] = None
    active: bool = False
    phase: str = "joining"
    recent_events: list = field(default_factory=list)

def pname(p): return p.name
def is_owner(uid): return uid == OWNER_ID
def is_staff(m, uid): return is_owner(uid) or uid == m.host_id or uid in SUDOS
def get_match(update):
    chat = update.effective_chat
    return MATCHES.get(chat.id) if chat else None
def player_for(m, uid):
    return m.players.get(uid)
def add_player(m, user, team=None):
    if user.id not in m.players:
        m.players[user.id] = Player(user.id, user.full_name)
    if team == "A" and user.id not in m.team_a: m.team_a.append(user.id)
    if team == "B" and user.id not in m.team_b: m.team_b.append(user.id)
def list_names(m, ids):
    return "\n".join(f"{i}. {m.players[x].name}" for i,x in enumerate(ids,1)) or "—"
async def send_media_or_text(bot, chat_id, key, caption):
    fid = MEDIA.get(key)
    try:
        if fid:
            if key.endswith("_video") or key in ("toss","batting_call","runup"):
                await bot.send_video(chat_id, fid, caption=caption)
            else:
                await bot.send_photo(chat_id, fid, caption=caption)
        else: await bot.send_message(chat_id, caption)
    except Exception:
        log.exception("Could not send media key %s", key)
        await bot.send_message(chat_id, caption)
async def cancel_job(context, name, chat_id):
    for job in context.job_queue.get_jobs_by_name(name + str(chat_id)): job.schedule_removal()
async def start_join_timer(context, m):
    chat_id=m.chat_id
    for seconds in (30,10):
        context.job_queue.run_once(join_reminder, 60-seconds, data={"chat_id":chat_id,"seconds":seconds}, name=f"reminder{seconds}{chat_id}")
    context.job_queue.run_once(join_timeout,60,data={"chat_id":chat_id},name=f"timeout{chat_id}")
async def join_reminder(context):
    d=context.job.data; m=MATCHES.get(d["chat_id"])
    if m and m.phase=="joining":
        await context.bot.send_message(m.chat_id, f"⏳ {d['seconds']} seconds left to join!")
async def join_timeout(context):
    m=MATCHES.get(context.job.data["chat_id"])
    if not m or m.phase!="joining": return
    if m.mode=="solo": await start_solo(m, context)
    elif m.mode=="team": await begin_captains(m, context)
    else: await begin_dual(m, context)

async def startcricket(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat=update.effective_chat; user=update.effective_user
    old=MATCHES.get(chat.id)
    if old and old.phase!="finished":
        await update.message.reply_text("A match is already running in this chat. End it first.")
        return
    kb=[[InlineKeyboardButton("🏏 Solo Mode",callback_data="mode:solo"),
         InlineKeyboardButton("👥 Team Mode",callback_data="mode:team")],
        [InlineKeyboardButton("⚔️ 1v1 Dual",callback_data="mode:dual")]]
    await update.message.reply_text(f"🏏 {user.mention_html()} is setting up a cricket match. Choose a mode:",
        reply_markup=InlineKeyboardMarkup(kb),parse_mode="HTML")
async def mode_callback(update, context):
    q=update.callback_query; await q.answer()
    mode=q.data.split(":")[1]; chat_id=q.message.chat_id; user=q.from_user
    if chat_id in MATCHES and MATCHES[chat_id].phase!="finished":
        await q.edit_message_text("A match is already active here."); return
    m=Match(chat_id,user.id,user.full_name,mode); MATCHES[chat_id]=m
    if mode=="solo":
        await q.edit_message_text("🏏 Solo match joining is open for 1 minute.\nUse /joinsolo to join and /leavesolo to leave.\nUse /startsolo to force start.")
        await start_join_timer(context,m)
    elif mode=="team":
        await q.edit_message_text("👥 Team joining is open for 1 minute.\n/jointeama — Team A\n/jointeamb — Team B")
        await start_join_timer(context,m)
    else:
        await q.edit_message_text("⚔️ 1v1 Dual: two players join using /joinsolo within 1 minute.")
        await start_join_timer(context,m)

async def joinsolo(update, context):
    m=get_match(update); u=update.effective_user
    if not m or m.phase!="joining" or m.mode not in ("solo","dual"):
        await update.message.reply_text("No Solo/Dual joining lobby is open."); return
    add_player(m,u)
    await update.message.reply_text(f"✅ {u.full_name} joined. Players: {len(m.players)}")
async def leavesolo(update, context):
    m=get_match(update); u=update.effective_user
    if not m or m.phase!="joining" or u.id not in m.players:
        await update.message.reply_text("You are not in an open Solo lobby."); return
    m.players.pop(u.id,None); await update.message.reply_text("You left the lobby.")
async def teams(update, context):
    m=get_match(update)
    if not m: await update.message.reply_text("No match found."); return
    await update.message.reply_text("🏏 Solo players:\n"+list_names(m,list(m.players)))
async def startsolo(update, context):
    m=get_match(update)
    if not m or m.mode not in ("solo","dual") or not is_staff(m,update.effective_user.id):
        await update.message.reply_text("Only the host/staff can force-start a Solo/Dual match."); return
    await start_solo(m,context)
async def start_solo(m,context):
    if m.phase!="joining": return
    ids=list(m.players)
    if m.mode=="dual" and len(ids)!=2:
        await context.bot.send_message(m.chat_id,"Dual needs exactly 2 joined players."); return
    if len(ids)<1:
        await context.bot.send_message(m.chat_id,"No players joined."); return
    m.phase="live"; m.active=True
    m.team_a=ids[:]; m.team_b=ids[:]
    m.batting_order=ids[:]; m.bowling_order=ids[:]
    m.batter_id=ids[0]; m.bowler_id=ids[1] if len(ids)>1 else ids[0]
    await send_media_or_text(context.bot,m.chat_id,"batting_squad","🏏 Solo players:\n"+list_names(m,ids))
    await choose_next_ball(m,context)
async def begin_dual(m,context):
    await start_solo(m,context)

async def jointeam(update,context,team):
    m=get_match(update); u=update.effective_user
    if not m or m.mode!="team" or m.phase!="joining":
        await update.message.reply_text("No Team match lobby is open."); return
    other=m.team_b if team=="A" else m.team_a
    own=m.team_a if team=="A" else m.team_b
    if u.id in other:
        await update.message.reply_text("You already joined the other team."); return
    if len(own)>=4:
        await update.message.reply_text("This team already has 4 players."); return
    add_player(m,u,team)
    await update.message.reply_text(f"✅ {u.full_name} joined Team {team}.")
async def jointeama(update,context): await jointeam(update,context,"A")
async def jointeamb(update,context): await jointeam(update,context,"B")
async def begin_captains(m,context):
    if m.phase!="joining": return
    if not m.team_a or not m.team_b:
        await context.bot.send_message(m.chat_id,"Both teams need at least one player. Match lobby remains open; host can add players with /add.")
        return
    m.phase="captains"
    await context.bot.send_message(m.chat_id,"🏏 Teams locked!\n\n🅰️ Team A\n"+list_names(m,m.team_a)+"\n\n🅱️ Team B\n"+list_names(m,m.team_b))
    kb=[[InlineKeyboardButton("👑 Captain A",callback_data="cap:A"),
         InlineKeyboardButton("👑 Captain B",callback_data="cap:B")]]
    await context.bot.send_message(m.chat_id,"Captains: first eligible player from each team to press their team's button wins.",reply_markup=InlineKeyboardMarkup(kb))
async def captain_callback(update,context):
    q=update.callback_query; await q.answer()
    m=MATCHES.get(q.message.chat_id); team=q.data.split(":")[1]; uid=q.from_user.id
    if not m or m.phase!="captains": return
    eligible=m.team_a if team=="A" else m.team_b
    if uid not in eligible: await q.answer("You are not in Team "+team,show_alert=True); return
    if team in m.captains: await q.answer("Captain already selected.",show_alert=True); return
    m.captains[team]=uid
    await q.message.reply_text(f"👑 {m.players[uid].name} is Captain {team}!")
    if len(m.captains)==2: await start_toss(m,context)
async def start_toss(m,context):
    m.phase="toss"
    await send_media_or_text(context.bot,m.chat_id,"toss","🪙 Toss time! Captain A, choose Heads or Tails.")
    kb=[[InlineKeyboardButton("Heads",callback_data="toss_call:Heads"),InlineKeyboardButton("Tails",callback_data="toss_call:Tails")]]
    await context.bot.send_message(m.chat_id,f"Captain A: {m.players[m.captains['A']].name}",reply_markup=InlineKeyboardMarkup(kb))
async def toss_callback(update,context):
    q=update.callback_query; await q.answer()
    m=MATCHES.get(q.message.chat_id)
    if not m or m.phase!="toss": return
    kind,val=q.data.split(":")
    if kind=="toss_call":
        if q.from_user.id!=m.captains["A"] or m.toss_call: await q.answer("Only Captain A can call, once.",show_alert=True); return
        m.toss_call=val
        kb=[[InlineKeyboardButton("Heads",callback_data="toss_result:Heads"),InlineKeyboardButton("Tails",callback_data="toss_result:Tails")]]
        await q.message.reply_text(f"Captain B ({m.players[m.captains['B']].name}), choose the toss result:",reply_markup=InlineKeyboardMarkup(kb))
    else:
        if q.from_user.id!=m.captains["B"] or m.toss_choice: await q.answer("Only Captain B can choose.",show_alert=True); return
        m.toss_choice=val
        winner="A" if val==m.toss_call else "B"
        await q.message.reply_text(f"🪙 {val}! Captain {winner} wins the toss. Choose batting or bowling:",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🏏 Bat",callback_data=f"toss_decision:{winner}:bat"),
            InlineKeyboardButton("🎯 Bowl",callback_data=f"toss_decision:{winner}:bowl")]]))
async def toss_decision(update,context):
    q=update.callback_query; await q.answer()
    m=MATCHES.get(q.message.chat_id)
    if not m or m.phase!="toss": return
    _,winner,decision=q.data.split(":")
    if q.from_user.id!=m.captains[winner]: await q.answer("Only toss winner can decide.",show_alert=True); return
    m.batting_team=winner if decision=="bat" else ("B" if winner=="A" else "A")
    m.bowling_team="B" if m.batting_team=="A" else "A"
    m.batting_order=m.team_a[:] if m.batting_team=="A" else m.team_b[:]
    m.bowling_order=m.team_b[:] if m.bowling_team=="B" else m.team_a[:]
    m.phase="live"; m.active=True
    await send_media_or_text(context.bot,m.chat_id,"batting_squad",f"🏏 Batting: Team {m.batting_team}\n"+list_names(m,m.batting_order))
    await send_media_or_text(context.bot,m.chat_id,"bowling_squad",f"🎯 Bowling: Team {m.bowling_team}\n"+list_names(m,m.bowling_order))
    await choose_next_ball(m,context)
async def choose_next_ball(m,context):
    if not m.active:return
    if m.balls>=OVERS_PER_INNINGS*6 or (m.target is not None and m.runs>=m.target):
        await finish_innings(m,context); return
    if m.batter_id not in m.batting_order: m.batter_id=m.batting_order[0]
    if m.bowler_id not in m.bowling_order: m.bowler_id=m.bowling_order[0]
    batter=m.players[m.batter_id]; bowler=m.players[m.bowler_id]
    await send_media_or_text(context.bot,m.chat_id,"batter_entry",f"🏏 Batter: {batter.name}")
    await send_media_or_text(context.bot,m.chat_id,"bowler_entry",f"🎯 Bowler: {bowler.name}")
    await send_media_or_text(context.bot,m.chat_id,"batting_call",f"🏏 {batter.name}, your turn! Open the bot DM and send /play.")
    url=f"https://t.me/{BOT_USERNAME}"
    await context.bot.send_message(m.chat_id,f"🎯 Bowling call — {bowler.name}, bowl from your DM.",
        reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🎯 Bowl Now",url=url)]]))
    await send_media_or_text(context.bot,m.chat_id,"runup","🏃 Bowler run-up!")
    await context.bot.send_message(m.chat_id,f"Batting: {m.runs}/{m.wickets} | Ball {m.balls+1} | Batter: {batter.name} | Bowler: {bowler.name}")
    DM_PENDING[m.batter_id]=(m.chat_id,"batter",m.code)
    DM_PENDING[m.bowler_id]=(m.chat_id,"bowler",m.code)
    try:
        await context.bot.send_message(m.batter_id,"🏏 Your batting turn. Send /play, then choose 0–6.")
        await context.bot.send_message(m.bowler_id,"🎯 Your bowling turn. Send /play, then choose the allowed number.")
    except Exception: pass
async def play(update,context):
    uid=update.effective_user.id; pending=DM_PENDING.get(uid)
    if not pending:
        await update.message.reply_text("No active ball assigned to you. Open the match's Bowl Now link and try again."); return
    chat_id,role,code=pending; m=MATCHES.get(chat_id)
    if not m or m.code!=code or not m.active:
        DM_PENDING.pop(uid,None); await update.message.reply_text("That ball is no longer active."); return
    if role=="batter":
        kb=[[InlineKeyboardButton(str(i),callback_data=f"ball:batter:{i}") for i in range(7)]]
        await update.message.reply_text("Choose your batting number (0–6):",reply_markup=InlineKeyboardMarkup(kb))
    else:
        low=1 if m.mode in ("solo","dual") else 0
        kb=[[InlineKeyboardButton(str(i),callback_data=f"ball:bowler:{i}") for i in range(low,7)]]
        await update.message.reply_text(f"Choose your bowling number ({low}–6):",reply_markup=InlineKeyboardMarkup(kb))
async def ball_callback(update,context):
    q=update.callback_query; await q.answer()
    _,role,num=q.data.split(":"); num=int(num)
    pending=DM_PENDING.get(q.from_user.id)
    if not pending: await q.answer("No active ball.",show_alert=True); return
    chat_id,expected,code=pending; m=MATCHES.get(chat_id)
    if not m or not m.active or m.code!=code or role!=expected:
        await q.answer("Not your turn.",show_alert=True); return
    if role=="batter":
        if q.from_user.id!=m.batter_id: return
        m._batter_choice=num
        await q.edit_message_text(f"Batting choice locked: {num}. Waiting for bowler.")
    else:
        if q.from_user.id!=m.bowler_id: return
        m._bowler_choice=num
        await q.edit_message_text(f"Bowling choice locked: {num}.")
    if hasattr(m,"_batter_choice") and hasattr(m,"_bowler_choice"):
        b=m._batter_choice; w=m._bowler_choice
        del m._batter_choice; del m._bowler_choice
        await resolve_ball(m,context,b,w)
async def resolve_ball(m,context,b,w):
    batter=m.players[m.batter_id]; bowler=m.players[m.bowler_id]
    m.balls+=1
    batter.last_choices.append(b); batter.last_choices=batter.last_choices[-4:]
    out=(b==w) or (len(batter.last_choices)==4 and len(set(batter.last_choices))==1)
    if out:
        m.wickets+=1; batter.outs+=1; bowler.wickets+=1
        await send_media_or_text(context.bot,m.chat_id,"wicket_video",f"💥 WICKET! {batter.name} is OUT! (Bowler: {bowler.name})")
        remaining=[x for x in m.batting_order if x!=m.batter_id]
        if remaining: m.batter_id=remaining[(m.wickets-1)%len(remaining)]
    else:
        runs=b
        m.runs+=runs; batter.runs+=runs
        key={0:"dot_ball_video",1:"one_video",2:"two_video",3:"three_video",4:"four_video",5:"five_video",6:"six_video"}[runs]
        await send_media_or_text(context.bot,m.chat_id,key,f"{runs} run(s)! {batter.name} scored {runs}.")
    await context.bot.send_message(m.chat_id,f"📊 Score: {m.runs}/{m.wickets} | Overs: {m.balls//6}.{m.balls%6}")
    DM_PENDING.pop(m.batter_id,None); DM_PENDING.pop(m.bowler_id,None)
    await choose_next_ball(m,context)
async def finish_innings(m,context):
    if m.mode!="team" or m.innings==2:
        await end_match(m,context); return
    m.target=m.runs+1; m.innings=2; m.runs=0; m.wickets=0; m.balls=0
    m.batting_team,m.bowling_team=m.bowling_team,m.batting_team
    m.batting_order=m.team_a[:] if m.batting_team=="A" else m.team_b[:]
    m.bowling_order=m.team_b[:] if m.bowling_team=="B" else m.team_a[:]
    m.batter_id=m.batting_order[0]; m.bowler_id=m.bowling_order[0]
    await context.bot.send_message(m.chat_id,f"🔁 Innings 2! Target: {m.target}")
    await choose_next_ball(m,context)
async def end_match(m,context):
    m.active=False; m.phase="finished"
    scores=sorted(m.players.values(),key=lambda p:p.runs+p.wickets*20,reverse=True)
    pom=scores[0] if scores else None
    await send_media_or_text(context.bot,m.chat_id,"match_end_video","🏁 Match finished!")
    if pom: await context.bot.send_message(m.chat_id,f"🏆 Player of the Match: {pom.name}\nRuns: {pom.runs} | Wickets: {pom.wickets}")
    await context.bot.send_message(m.chat_id,f"Final score: {m.runs}/{m.wickets}")
async def batting(update,context):
    m=get_match(update)
    if not m: await update.message.reply_text("No match."); return
    if context.args:
        await select_player(update,m,"batting",context.args[0]); return
    ids=m.batting_order or (m.team_a if m.mode=="team" and m.batting_team=="A" else m.team_b if m.mode=="team" else list(m.players))
    await update.message.reply_text("🏏 Batting squad:\n"+list_names(m,ids))
async def bowling(update,context):
    m=get_match(update)
    if not m: await update.message.reply_text("No match."); return
    if context.args:
        await select_player(update,m,"bowling",context.args[0]); return
    ids=m.bowling_order or (m.team_b if m.mode=="team" and m.bowling_team=="B" else m.team_a if m.mode=="team" else list(m.players))
    await update.message.reply_text("🎯 Bowling squad:\n"+list_names(m,ids))
async def select_player(update,m,role,arg):
    if not is_staff(m,update.effective_user.id): await update.message.reply_text("Host/staff only."); return
    try: n=int(arg)
    except ValueError: await update.message.reply_text(f"Usage: /{role} NUMBER"); return
    ids=m.batting_order if role=="batting" else m.bowling_order
    if not 1<=n<=len(ids): await update.message.reply_text("Invalid player number."); return
    if role=="batting": m.batter_id=ids[n-1]
    else: m.bowler_id=ids[n-1]
    await update.message.reply_text(f"✅ {m.players[ids[n-1]].name} selected for {role}.")
async def shift(update,context):
    m=get_match(update)
    if not m or not is_staff(m,update.effective_user.id):
        await update.message.reply_text("Host/staff only."); return
    if len(context.args)<2:
        await update.message.reply_text("Usage: /shift PLAYER_NUMBER TEAM_A_OR_B"); return
    try: n=int(context.args[0]); team=context.args[1].upper()
    except ValueError: await update.message.reply_text("Usage: /shift PLAYER_NUMBER A/B"); return
    source=m.batting_order if n<=len(m.batting_order) else []
    if team not in ("A","B") or not source: await update.message.reply_text("Invalid player/team."); return
    uid=source[n-1]
    for arr in (m.team_a,m.team_b):
        if uid in arr: arr.remove(uid)
    (m.team_a if team=="A" else m.team_b).append(uid)
    await update.message.reply_text(f"Shifted {m.players[uid].name} to Team {team}.")
async def rebat(update,context):
    m=get_match(update)
    if not m or not is_staff(m,update.effective_user.id):
        await update.message.reply_text("Host/staff only."); return
    if not context.args: await update.message.reply_text("Usage: /rebat PLAYER_NUMBER"); return
    try:n=int(context.args[0]); uid=m.batting_order[n-1]
    except (ValueError,IndexError): await update.message.reply_text("Invalid player number."); return
    m.batter_id=uid; await update.message.reply_text(f"🔁 {m.players[uid].name} returns to bat.")
async def add(update,context):
    m=get_match(update)
    if not m or not is_staff(m,update.effective_user.id):
        await update.message.reply_text("Host/staff only."); return
    if not update.message.reply_to_message or not update.message.reply_to_message.from_user or not context.args:
        await update.message.reply_text("Reply to a player's message: /add A or /add B"); return
    team=context.args[0].upper()
    if team not in ("A","B"): await update.message.reply_text("Use /add A or /add B"); return
    add_player(m,update.message.reply_to_message.from_user,team)
    await update.message.reply_text(f"Added to Team {team}.")
async def sudo(update,context):
    if not is_owner(update.effective_user.id): return
    target=update.message.reply_to_message.from_user.id if update.message.reply_to_message else (int(context.args[0]) if context.args and context.args[0].isdigit() else None)
    if not target: await update.message.reply_text("Reply to a user or use /sudo USER_ID"); return
    SUDOS.add(target); await update.message.reply_text(f"✅ {target} is now Sudo.")
async def rmsudo(update,context):
    if not is_owner(update.effective_user.id): return
    target=update.message.reply_to_message.from_user.id if update.message.reply_to_message else (int(context.args[0]) if context.args and context.args[0].isdigit() else None)
    if not target: await update.message.reply_text("Reply to a user or use /rmsudo USER_ID"); return
    SUDOS.discard(target); await update.message.reply_text(f"Removed Sudo from {target}.")
async def endmatch_cmd(update,context):
    m=get_match(update)
    if not m: await update.message.reply_text("No match."); return
    uid=update.effective_user.id
    if not is_staff(m,uid): await update.message.reply_text("Not authorized."); return
    if uid in SUDOS and OWNER_ID in m.players:
        await update.message.reply_text("Sudo cannot end a match when the bot owner is a participant."); return
    await end_match(m,context)
async def setmedia(update,context):
    if not is_owner(update.effective_user.id): return
    if not context.args or context.args[0] not in MEDIA_KEYS or not update.message.reply_to_message:
        await update.message.reply_text("Reply to a photo/video with /setmedia KEY. Keys: "+", ".join(MEDIA_KEYS)); return
    msg=update.message.reply_to_message
    fid=msg.video.file_id if msg.video else msg.animation.file_id if msg.animation else msg.photo[-1].file_id if msg.photo else None
    if not fid: await update.message.reply_text("Reply to a photo or video."); return
    MEDIA[context.args[0]]=fid; save_media(MEDIA)
    await update.message.reply_text(f"✅ Saved media key: {context.args[0]}")
async def media(update,context):
    await update.message.reply_text("Media keys:\n"+"\n".join(f"{k}: {'SET' if MEDIA.get(k) else 'not set'}" for k in MEDIA_KEYS))
async def start(update,context):
    if context.args and context.args[0].startswith("bowl_"):
        await update.message.reply_text("Welcome! Use /play when it is your turn.")
    else:
        await update.message.reply_text("🏏 Spidey Cricket Bot ready! Add me to a group and use /Startcricket.")
async def error_handler(update,context):
    log.exception("Update failed",exc_info=context.error)

def build_app():
    app=Application.builder().token(TOKEN).build()
    handlers=[
        CommandHandler("start",start),CommandHandler("Startcricket",startcricket),
        CommandHandler("joinsolo",joinsolo),CommandHandler("leavesolo",leavesolo),
        CommandHandler("teams",teams),CommandHandler("startsolo",startsolo),
        CommandHandler("jointeama",jointeama),CommandHandler("jointeamb",jointeamb),
        CommandHandler("play",play),CommandHandler("batting",batting),CommandHandler("bowling",bowling),
        CommandHandler("shift",shift),CommandHandler("rebat",rebat),CommandHandler("add",add),
        CommandHandler("sudo",sudo),CommandHandler("rmsudo",rmsudo),
        CommandHandler("endmatch",endmatch_cmd),CommandHandler("setmedia",setmedia),CommandHandler("media",media),
        CallbackQueryHandler(mode_callback,pattern=r"^mode:"),
        CallbackQueryHandler(captain_callback,pattern=r"^cap:"),
        CallbackQueryHandler(toss_callback,pattern=r"^toss_(call|result):"),
        CallbackQueryHandler(toss_decision,pattern=r"^toss_decision:"),
        CallbackQueryHandler(ball_callback,pattern=r"^ball:"),
    ]
    for h in handlers: app.add_handler(h)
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
    if not TOKEN:
        raise SystemExit("BOT_TOKEN missing. Set it in .env or environment variables.")
    asyncio.run(run_bot())

if __name__=="__main__":
    main()
