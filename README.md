# SnapStreak Manager

A Telegram-controlled daily checklist and monitoring dashboard. It prepares a daily reminder with your selected friend list and optional common image, then lets you manually record the result for each friend.

## Important capability boundary

This application **does not log into Snapchat, automate Snapchat's browser/app, send Snaps, scrape private Snapchat data, or verify live streak counts**. Snapchat does not provide a supported public API for ordinary friend-to-friend Snap sending. The app is a reminder and manual tracking tool only.

## Features

- FastAPI web dashboard protected by HTTP Basic authentication
- Telegram bot restricted to the configured admin account
- Add/remove/select/deselect friends
- Daily reminder schedule and pause/resume
- Upload one common reminder image (stored in PostgreSQL)
- Daily checklist with completed/failed/pending states
- Manually recorded streak counts and last-confirmed date
- Session history and Telegram status/history commands
- PostgreSQL persistence

## Files

- `app/main.py`: API, dashboard, Telegram webhook, database and scheduler endpoint
- `.github/workflows/daily-reminder.yml`: daily trigger (08:00 IST by default)
- `render.yaml`: Render service blueprint
- `.env.example`: environment variable template

## Required services

1. Supabase PostgreSQL database
2. Telegram bot created with @BotFather
3. Render Web Service
4. GitHub repository with Actions enabled

## Environment variables

Set these in Render (do not commit secrets):

- `BOT_TOKEN`: Telegram bot token from BotFather
- `ADMIN_ID`: numeric Telegram user ID allowed to control the bot
- `DATABASE_URL`: PostgreSQL connection URL from Supabase
- `APP_BASE_URL`: public Render URL, without trailing slash
- `TELEGRAM_WEBHOOK_SECRET`: random secret used to validate Telegram webhook calls
- `CRON_SECRET`: a different random secret protecting `/api/daily`
- `DASHBOARD_USERNAME`: dashboard username (default `admin`)
- `DASHBOARD_PASSWORD`: strong dashboard password
- `TIMEZONE`: default `Asia/Kolkata`
- `DAILY_TIME`: default `08:00`

Use a Supabase connection string reachable from Render. If the direct database endpoint is not reachable, use the Supabase Session Pooler URL. Do not put credentials in source code or Copilot chat.

## Deploy

1. Create a Supabase project and copy its PostgreSQL connection string.
2. Create a Telegram bot with @BotFather and obtain your numeric ID using @userinfobot.
3. Push this folder to a private GitHub repository. Ensure `.env` is not committed.
4. In Render, create a Web Service from the repository:
   - Runtime: Python
   - Build: `pip install -r requirements.txt`
   - Start: `uvicorn app.main:app --host 0.0.0.0 --port $PORT`
5. Add all environment variables above and deploy.
6. Once deployed, open `https://YOUR-SERVICE.onrender.com/`. The browser will ask for HTTP Basic credentials; use `DASHBOARD_USERNAME` and `DASHBOARD_PASSWORD`.
7. In GitHub repository Settings → Secrets and variables → Actions, add:
   - `APP_URL`: Render service URL, e.g. `https://YOUR-SERVICE.onrender.com`
   - `CRON_SECRET`: exactly the same value configured in Render
8. In GitHub → Actions, run **SnapStreak Daily Reminder** manually to test the Telegram reminder.

## Telegram commands

- `/start`
- `/add username`
- `/remove username`
- `/select username`
- `/deselect username`
- `/friends`
- `/complete username`
- `/pending username`
- `/time HH:MM`
- `/status`
- `/history`
- `/pause`
- `/resume`
- `/snap`

`/complete username` records a manual confirmation. It does not verify Snapchat delivery.

## Changing the daily time

GitHub Actions schedules use UTC. India is UTC+05:30. Convert the desired IST time to UTC and update the cron expression in `.github/workflows/daily-reminder.yml`, then commit and push the change.

Examples:
- 08:00 IST → `30 2 * * *`
- 09:00 IST → `30 3 * * *`
- 07:30 IST → `0 2 * * *`

Also set the same local time in the dashboard or with `/time HH:MM`.

GitHub scheduled workflows may be delayed during periods of high load. Render Free services may sleep when idle and take time to wake. Therefore, exact-to-the-minute delivery is not guaranteed on free hosting.

## Local syntax check

```bash
python -m py_compile app/main.py
```

For local execution, set the environment variables in your shell and run:

```bash
uvicorn app.main:app --reload
```

The app creates its database tables at startup. PostgreSQL must be reachable.

## Security

- Never share your Telegram token, database password, or dashboard password.
- Keep the GitHub repository private.
- Use HTTPS on the hosted service.
- Use a long, unique dashboard password.
- Rotate any secret that is accidentally exposed.
