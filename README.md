# ISMB Staff Management Discord Bot

A Discord bot built for the **ISMB** staff team to track staff activity (Discord messages, voice channels, DM check-ins, and optional in-game activity), send two weekly inactivity warnings by DM, notify admins in a configured channel, demote staff who remain inactive for three weeks, and promote active staff on a configurable schedule.

## Features

- **Configurable Staff Role Ladder (`/setup_ladder`)**: Set up to 8 ordered staff roles (lowest → highest) for your ISMB team.
- **Activity Tracking**:
  - Discord server messages & voice channel presence (ignores AFK channels and self-deafened users, with a 5-minute cooldown so spam cannot farm points).
  - Manual `/checkin` command or **"I'm Active (Check In)"** button on warning messages.
  - Direct DM replies to the bot immediately clear active warnings.
  - Optional in-game tracking via a configured `#game-logs` Discord channel (`/link_game` + `game_log_channel`) or HTTP webhook (`POST /activity`).
- **Three-Week Inactivity & Auto-Demotion Flow**:
  - After `inactivity_days` (default `7` days), the bot sends the first warning by **DM** and posts an admin notice in `log_channel`.
  - After another `warning_interval_hours` (default `168` hours / 7 days) with no activity, it sends the second DM warning and posts another admin notice.
  - After one more week without activity, it demotes the staff member one rank down, DMs them about the demotion, and posts an admin notice. A member at the lowest staff rank is removed from that rank and can receive the optional `demoted_role`.
- **Active Staff Promotions**:
  - Every `promotion_interval_days` (default `14` days / 2 weeks; configurable to `7` for weekly), active staff with `0` warnings and at least `min_active_events_for_promo` (default `15`) activity points are promoted 1 rank up the ladder.
- **Excused Leave (`/leave`) & Manual Controls (`/promote`, `/demote`, `/run_check`)**:
  - Put traveling/busy staff on excused leave so they won't be warned or demoted.

---

## Setup Guide

### 1. Discord Developer Portal
1. Create an application at the [Discord Developer Portal](https://discord.com/developers/applications) and add a **Bot**.
2. Under **Bot → Privileged Gateway Intents**, enable:
   - **Server Members Intent**
   - **Message Content Intent**
3. Invite the bot to your ISMB server with `bot` and `applications.commands` scopes and permissions:
   - **Manage Roles**
   - **Send Messages**
   - **Embed Links**
   - **Read Message History**
4. **Important Role Hierarchy**: In your Discord server's **Server Settings → Roles**, drag the bot's role **above** all ISMB staff roles in the ladder so it can add/remove them.

### 2. Local Configuration & Running
```powershell
copy .env.example .env
# Edit .env and paste your DISCORD_BOT_TOKEN (and set GAME_WEBHOOK_SECRET)

.\.venv\Scripts\python.exe run.py
```

### 3. First-Time Server Setup in Discord
1. Run `/setup_ladder` with your ISMB staff roles ordered from **lowest rank to highest rank** (`role1` ... `role7`).
2. Run `/config` to set your channels and rules, for example:
   - `log_channel`: private admin channel for warning, promotion, and demotion notices
   - `max_warnings`: `2`
   - `inactivity_days`: `7`
   - `warning_interval_hours`: `168`
   - `promotion_interval_days`: `14` (2 weeks, or `7` for weekly)
3. Optionally link in-game usernames using `/link_game` and configure `game_log_channel`.
4. Check `/staff_status` or test with `/run_check dry_run:true`.

---

## Optional In-Game Webhook (`POST /activity`)

If your game server can send HTTP requests when staff are active in-game:

```http
POST http://127.0.0.1:8765/activity
Content-Type: application/json
X-ISMB-Secret: <your GAME_WEBHOOK_SECRET>

{
  "guild_id": 123456789012345678,
  "game_username": "PlayerName"
}
```
(You can also pass `"discord_id": 987654321098765432` instead of `"game_username"`.)

---

## Running Tests

```powershell
.\.venv\Scripts\python.exe -m pytest -v
```
