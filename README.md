# Spidey Cricket Bot

Python 3.10+ Telegram cricket game bot using `python-telegram-bot` v21.

## Install
```bash
python -m venv .venv
# Linux/macOS:
source .venv/bin/activate
# Windows:
.venv\\Scripts\\activate
pip install -r requirements.txt
cp .env.example .env
```
Edit `.env` with the bot token and numeric Telegram owner ID, then:
```bash
python main.py
```

## Hosting
Upload the project to GitHub, connect the repository to FadeHost, set the start command to `python main.py`, and add `BOT_TOKEN`, `OWNER_ID`, and `BOT_USERNAME` as environment variables.

## First-time DM setup
Every player who will submit a ball action must open the bot and press **Start** once. Telegram does not allow bots to initiate private chats. In a match, use the **Bowl Now** button to open the bot DM, then send `/play` and follow the prompt.

## Commands
- `/Startcricket` — host opens a match and chooses Solo / Team / 1v1.
- Solo: `/joinsolo`, `/leavesolo`, `/teams`, `/startsolo`
- Team: `/jointeama`, `/jointeamb`
- Match controls: `/batting`, `/batting N`, `/bowling`, `/bowling N`, `/shift`, `/rebat`, `/add`
- Permissions: `/sudo` (reply to a user or pass a numeric user ID), `/rmsudo`
- `/setmedia KEY` (reply to a Telegram media message) — owner only. `/media` shows keys.
- `/endmatch` — host/owner, with owner-protection rule for sudo users.

## Media keys
`toss`, `batting_squad`, `bowling_squad`, `batter_entry`, `bowler_entry`,
`batting_call`, `runup`, `dot_ball_video`, `one_video`, `two_video`,
`three_video`, `four_video`, `five_video`, `six_video`, `wicket_video`.

Send a media item in the group, reply to it with `/setmedia KEY`. Media IDs are saved in `media_keys.json`.

## Rules implemented
- Team bowler chooses 0–6; Solo/1v1 bowler chooses 1–6.
- Batter chooses 0–6 in all modes. A matching batter/bowler number is a wicket; otherwise the batter's number is added as runs. Batter's 0 is a dot ball.
- Four consecutive identical batter choices cause the batter to be out (as discussed, interpreted as any same number repeated four times).
- Team captains are claimed by the first eligible player to press their team's captain button.
- Toss: one captain calls Heads/Tails, the other chooses the toss; winner chooses bat/bowl.
- Player of the Match is selected automatically by runs + wickets (simple built-in points formula).

## Notes / assumptions
This is a first testable implementation. The initial spec did not define innings length, overs, tie-breakers, extras, or exact toss-caller selection. This version uses a configurable default of 6 overs per innings (`OVERS_PER_INNINGS` in `main.py`) and a simple toss flow. Review it in a private test group before production use.
