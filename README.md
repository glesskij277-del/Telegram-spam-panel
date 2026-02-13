# Telegram Admin Panel (Aiogram + Telethon)

This project is a small Telegram bot that acts as an admin panel for managing a single Telethon account/session:
- manage a list of target chats
- (optional) join chats by `@username` / ID / `t.me/...` invite links
- run per-chat tasks with per-chat delays (+ jitter)
- send by forwarding messages from **Saved Messages** (randomly from the last `N` saved messages)
- run a delivery check (did we send anything recently in each chat)

## Project Files
- `main.py` - bot + Telethon client
- `chats.json` - target chats list and per-chat settings (local, not for Git)
- `global_config.json` - global settings (local, not for Git)
- `private_config.json` - secrets (local, not for Git)
- `*.session*` - Telethon session files (local, not for Git)

Example configs:
- `chats.example.json`
- `global_config.example.json`
- `private_config.example.json`

## Requirements
- Python 3.10+ (tested on Windows)
- Telegram API credentials (`API_ID`, `API_HASH`)
- Telegram bot token (`BOT_TOKEN`)
- A phone number for Telethon login (`PHONE`)

Install deps:
```powershell
python -m pip install -r requirements.txt
```

## Configuration (Secrets)
You must provide runtime settings via one of the options below.

### Option A: ENV (recommended)
Set variables (PowerShell example):
```powershell
$env:API_ID="123456"
$env:API_HASH="..."
$env:BOT_TOKEN="123456:ABC..."
$env:PHONE="+79991234567"
$env:ADMIN_ID="123456789"
$env:SESSION_FILE="session"
python main.py
```

You can use `.env.example` as a reference (this project does not auto-load `.env`).

### Option B: `private_config.json`
Create `private_config.json` (copy from `private_config.example.json`) and fill in values:
```json
{
  "api_id": 123456,
  "api_hash": "YOUR_API_HASH",
  "bot_token": "123456:ABCDEF...",
  "phone": "+79991234567",
  "admin_id": 123456789,
  "session_file": "session"
}
```

## Global Settings (`global_config.json`)
Copy `global_config.example.json` to `global_config.json`.

Keys:
- `saved_pick_last_n`: how many last messages from **Saved Messages** participate (1 = always the latest)
- `saved_avoid_repeat`: avoid sending the same saved message twice in a row to the same chat (when possible)
- `check_depth`: how deep to scan for delivery check
- `account_spam_enabled`: if `true`, goes through all dialogs on the account (groups/channels only)
- `account_spam_delay`, `account_spam_jitter_min`, `account_spam_jitter_max`: delay settings for that mode

## Chats List (`chats.json`)
Copy `chats.example.json` to `chats.json`.

Per chat fields:
- `enabled`: `true|false`
- `delay`: base delay in seconds
- `jitter_min`, `jitter_max`: random add-on in seconds

## Usage
Run:
```powershell
python main.py
```

In Telegram (as `ADMIN_ID`), open the bot and use:
- `Добавить чаты` to send a list of chats (space/newline separated)
- `Вступать в чаты` to join those chats (if needed)
- `Управление чатами` to enable/disable and change delays
- `Выбрать кол-во сообщений` to choose 1/2/3 last saved messages for forwarding
- `Проверка по чатам` for a simple delivery check

## Security Notes
- Do not commit `private_config.json`, `chats.json`, `global_config.json` or `*.session*` to GitHub.
- This repo contains `.gitignore` for those files, but always double-check before publishing.

## Publishing To GitHub
`git` is not required if you use GitHub API upload, but you will need a GitHub token.

This repo includes `scripts/publish_github.ps1` which uploads a curated set of files (without secrets/sessions).

Usage:
```powershell
$env:GITHUB_TOKEN="ghp_..."   # token with repo access
$env:GITHUB_OWNER="your-user-or-org"
$env:GITHUB_REPO="repo-name"
pwsh .\\scripts\\publish_github.ps1
```
