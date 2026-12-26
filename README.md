# Spidey Cricket Bot — Solo Edition

Python 3.10+ Telegram group cricket game bot.

## Files
- `main.py` — complete Solo Mode bot
- `requirements.txt` — dependencies
- `media_keys.json` — created automatically after media is set

## Environment variables
Set these in your hosting dashboard:
- `BOT_TOKEN` — token from BotFather
- `OWNER_ID` — your numeric Telegram user ID
- `BOT_USERNAME` — bot username without @ (used only for reference/configuration)

## Install and run
```bash
pip install -r requirements.txt
python main.py
```

Hosting start command:
```bash
python main.py
```

## First-time setup
Every player who may bowl must open the bot in private chat and press **Start** once. Telegram bots cannot start a private conversation with a user.

## Solo match flow
1. Add the bot to a Telegram group.
2. Use `/startcricket` in the group.
3. Choose a 3-ball or 6-ball spell.
4. Players use `/joinsolo`; `/leavesolo` leaves the queue.
5. Queue lasts 50 seconds. Host can use `/forcestart`.
6. The bot assigns the first two players as batter and bowler. Host can change them with `/batting N` and `/bowling N`.
7. Bowler chooses 1–6 in private chat; batter chooses 1–6 in the group.
8. Matching numbers = OUT. Different numbers = runs equal to the batter's number.

## Timers
- Queue, bowler delivery and batter shot selection: 50 seconds.
- Reminders at 30, 15 and 5 seconds remaining.
- Each reminder is automatically deleted after 15 seconds.
- Batter timeout = OUT.
- Bowler timeout = removed from active match; `/rejoin` sends a request to the host.

## Commands
- `/startcricket` — group-only Solo setup
- `/joinsolo` — join queue; during a live match, request to join
- `/leavesolo` — leave the queue
- `/teams` — show Solo lineup
- `/forcestart` — host starts early
- `/rejoin` — request re-entry after being removed
- `/scoreboard` — player scores
- `/batting N` — host selects batter
- `/bowling N` — host selects bowler
- `/setmedia KEY` — owner sets global media by replying to a photo/video/GIF
- `/media` — show global media status
- `/endmatch` — host ends match
- `/help` — command list

## Global media keys
`solo`, `runup`, `stance`, `1run`, `2runs`, `3runs`, `4runs`, `5runs`, `6runs`, `wicket`

Example:
1. Send a photo, video or GIF in a chat where the bot can access it.
2. Reply to that media message with `/setmedia runup`.
3. The saved media is used globally in all groups.

## Notes
- Player of the Match is selected automatically from runs and wickets.
- The Player of the Match announcement uses the selected player's Telegram profile photo when Telegram makes it available to the bot.
- Match state is kept in memory; restarting the bot ends the in-progress match state. Global media keys are stored in `media_keys.json`.
- Test in a private test group before using in a large group.
