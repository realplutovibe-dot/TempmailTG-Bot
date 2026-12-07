# Temp Mail Bot — Render deployment

| File | Purpose |
|---|---|
| `app.py` | The bot (your original code + the fixes listed below) |
| `hosting.py` | Health web server, keep-alive pinger, GitHub backup/restore |
| `requirements.txt` | Dependencies (Render installs them at build time) |
| `render.yaml` | One-click Render blueprint |
| `.env.example` | Variable names for local runs |

## 1. Keys / accounts you need

| What | Where | Required? |
|---|---|---|
| **Bot token** | Telegram → **@BotFather** → `/newbot` (or `/revoke` for a new one) | Yes |
| **Your Telegram user ID** (`ADMIN_IDS`) | Message **@userinfobot** | Yes |
| **API ID + API hash** (`TG_API_ID`, `TG_API_HASH`) | https://my.telegram.org → *API development tools* | Optional — the code has a public default pair, but get your own |
| **GitHub token** (`GITHUB_TOKEN`) | GitHub → Settings → Developer settings → *Fine-grained tokens* | Yes, for backups |
| Mail providers (temp-mail.io, mail.tm, inboxes.com, maildrop.cc, guerrillamail) | — | **No keys needed** |

## 2. Setup

1. **Revoke any bot token that was ever pasted in a file or chat** (BotFather → `/revoke`) and use the new one.
2. Create **two GitHub repos**:
   - **code repo** — push the contents of this folder here;
   - **data repo** — **PRIVATE**, tick *Add a README* (the branch must exist). The DB contains mailbox tokens/passwords and mail bodies.
   Keeping them separate also stops backup commits from re-deploying the bot.
3. Create a **fine-grained GitHub token**: *Only select repositories* → the data repo → *Repository permissions → Contents: Read and write*.
4. Render → **New + → Blueprint** → choose the code repo → fill in the prompted variables → Deploy.
   (Manual alternative: New Web Service, build `pip install -r requirements.txt`, start `python app.py`, plan Free, add the variables below.)
5. **External pinger (recommended):** create a free monitor on UptimeRobot or cron-job.org that requests `https://<your-service>.onrender.com/health` every 5 minutes.

## 3. Environment variables

| Variable | Default | Notes |
|---|---|---|
| `BOT_TOKEN` | — | required |
| `ADMIN_IDS` | `6652975223` | comma-separated |
| `TG_API_ID`, `TG_API_HASH` | public pair | your own recommended |
| `GITHUB_TOKEN`, `GITHUB_REPO` | — | `GITHUB_REPO` = `owner/name`; backup is off if missing |
| `GITHUB_BRANCH` | `main` | |
| `GITHUB_DB_PATH` | `data/tempmail_bot.db` | file path inside the data repo |
| `BACKUP_INTERVAL` | `180` | seconds to batch changes before one push (min 30) |
| `PING_INTERVAL` | `300` | self-ping period |
| `KEEPALIVE_URL` | `RENDER_EXTERNAL_URL` | set by Render automatically |
| `OPEN_ACCESS` | `1` | `0` = allow-list only |
| `BOT_USERNAME` | auto-detected | only to override |
| `PYTHON_VERSION` | `3.12.8` | set in `render.yaml` |

## 4. How persistence works

- The bot keeps **its own SQLite database** (`tempmail_bot.db`): users, allow/ban lists, force-join channels, your mailboxes (address + token + password) and every received message (body, OTP, links). Mail providers only hold mail temporarily — this DB is the permanent copy.
- Every real write marks the DB "dirty". A **background thread** waits `BACKUP_INTERVAL` seconds (so bursts become one push), takes a consistent snapshot (`sqlite3` backup API) and uploads it with the GitHub Contents API. The bot never waits for it.
- On **SIGTERM** (every Render deploy/restart) the bot does one last push, then exits cleanly.
- On **boot**, if the disk is empty, `hosting.py` downloads the DB from GitHub *before* the bot starts, and the saved mailboxes resume monitoring.
- Safety: if GitHub is unreachable at boot, the bot exits instead of starting empty (an empty DB could later overwrite your good backup). A wrong token/repo name disables backups loudly instead of crashing.
- Not backed up: the Telethon `.session` file (re-created from the bot token) and plain "last active" timestamps (they'd cause a commit per message).
- Every push is a git commit that stores the whole DB. For a busy bot, raise `BACKUP_INTERVAL` and occasionally squash the data repo's history.

## 5. Admin commands added

- `/backup` — push the DB to GitHub right now.
- `/dbinfo` — now shows GitHub backup status.

## 6. Checking it works

Render logs should show, in order:
```
[hosting] health server listening on 0.0.0.0:10000
[hosting] no backup on GitHub yet -- fresh start      (first run)   |   restored DB from GitHub   (later runs)
[hosting] backup worker started
[hosting] keep-alive pinging https://...
✅ MTProto connected as @yourbot
```
Then send the bot a few commands, wait `BACKUP_INTERVAL` seconds (or run `/backup`) and look for `data/tempmail_bot.db` in the data repo. To test a restore: Render → *Manual Deploy → Restart service*, then check the log for `restored DB from GitHub`.

## 7. Limits to know about

- Render free web services spin down after 15 min without inbound HTTP, have an ephemeral disk, may restart at any time, and share **750 free hours/month** per workspace (one always-on service ≈ 744 h).
- The self-ping only works while the instance is awake; the external pinger is what wakes it if it ever sleeps.
- `api.internal.temp-mail.io` is an unofficial internal API and can change or rate-limit without notice.
