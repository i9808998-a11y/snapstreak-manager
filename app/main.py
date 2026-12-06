import os
import io
import hmac
import base64
import logging
from datetime import datetime, date
from zoneinfo import ZoneInfo
from typing import Optional

import httpx
import psycopg
from psycopg.rows import dict_row
from fastapi import FastAPI, Request, HTTPException, Depends, UploadFile, File, Form
from fastapi.responses import HTMLResponse, RedirectResponse, JSONResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from contextlib import asynccontextmanager

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("snapstreak-manager")

BOT_TOKEN = os.getenv("BOT_TOKEN", "")
ADMIN_ID = os.getenv("ADMIN_ID", "")
DATABASE_URL = os.getenv("DATABASE_URL", "")
APP_BASE_URL = os.getenv("APP_BASE_URL", "").rstrip("/")
TELEGRAM_WEBHOOK_SECRET = os.getenv("TELEGRAM_WEBHOOK_SECRET", "")
CRON_SECRET = os.getenv("CRON_SECRET", "")
DASHBOARD_USERNAME = os.getenv("DASHBOARD_USERNAME", "admin")
DASHBOARD_PASSWORD = os.getenv("DASHBOARD_PASSWORD", "")
TIMEZONE = os.getenv("TIMEZONE", "Asia/Kolkata")
DEFAULT_DAILY_TIME = os.getenv("DAILY_TIME", "08:00")
TZ = ZoneInfo(TIMEZONE)
security = HTTPBasic()

SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    daily_time TEXT NOT NULL DEFAULT '08:00',
    enabled BOOLEAN NOT NULL DEFAULT TRUE,
    timezone TEXT NOT NULL DEFAULT 'Asia/Kolkata',
    reminder_image BYTEA,
    reminder_image_name TEXT,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
INSERT INTO settings (id, daily_time, enabled, timezone)
VALUES (1, %s, TRUE, %s) ON CONFLICT (id) DO NOTHING;

CREATE TABLE IF NOT EXISTS friends (
    id BIGSERIAL PRIMARY KEY,
    username TEXT NOT NULL UNIQUE,
    selected BOOLEAN NOT NULL DEFAULT TRUE,
    manual_streak INTEGER,
    last_confirmed_date DATE,
    notes TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS sessions (
    id BIGSERIAL PRIMARY KEY,
    session_date DATE NOT NULL UNIQUE,
    scheduled_time TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'created',
    total_friends INTEGER NOT NULL DEFAULT 0,
    completed_count INTEGER NOT NULL DEFAULT 0,
    failed_count INTEGER NOT NULL DEFAULT 0,
    pending_count INTEGER NOT NULL DEFAULT 0,
    started_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    finished_at TIMESTAMPTZ,
    report_message TEXT
);

CREATE TABLE IF NOT EXISTS session_friends (
    id BIGSERIAL PRIMARY KEY,
    session_id BIGINT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    friend_id BIGINT REFERENCES friends(id) ON DELETE SET NULL,
    username TEXT NOT NULL,
    result TEXT NOT NULL DEFAULT 'pending',
    confirmed_at TIMESTAMPTZ,
    UNIQUE(session_id, username)
);

CREATE TABLE IF NOT EXISTS activity_log (
    id BIGSERIAL PRIMARY KEY,
    event TEXT NOT NULL,
    details TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
"""

def db():
    if not DATABASE_URL:
        raise RuntimeError("DATABASE_URL is not configured")
    return psycopg.connect(DATABASE_URL, row_factory=dict_row, connect_timeout=15)

def init_db():
    with db() as conn:
        with conn.cursor() as cur:
            for statement in SCHEMA.split(";"):
                statement = statement.strip()
                if not statement:
                    continue

                if statement.startswith("INSERT INTO settings"):
                    cur.execute(
                        statement,
                        (DEFAULT_DAILY_TIME, TIMEZONE)
                    )
                else:
                    cur.execute(statement)

        conn.commit()

def log_event(event: str, details: str = ""):
    with db() as conn:
        conn.execute("INSERT INTO activity_log(event, details) VALUES (%s, %s)", (event, details))
        conn.commit()

def current_local_date():
    return datetime.now(TZ).date()

async def telegram(method: str, data=None, files=None):
    if not BOT_TOKEN:
        raise RuntimeError("BOT_TOKEN is not configured")
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/{method}"
    async with httpx.AsyncClient(timeout=35) as client:
        response = await client.post(url, data=data, files=files)
        response.raise_for_status()
        result = response.json()
        if not result.get("ok"):
            raise RuntimeError(f"Telegram API error: {result}")
        return result.get("result")

async def send_admin_message(text: str):
    if not ADMIN_ID:
        raise RuntimeError("ADMIN_ID is not configured")
    return await telegram("sendMessage", {"chat_id": ADMIN_ID, "text": text})

def get_settings():
    with db() as conn:
        row = conn.execute("SELECT * FROM settings WHERE id=1").fetchone()
    return row

def authorized_dashboard(credentials: HTTPBasicCredentials = Depends(security)):
    good_user = hmac.compare_digest(credentials.username, DASHBOARD_USERNAME)
    good_pass = hmac.compare_digest(credentials.password, DASHBOARD_PASSWORD)
    if not DASHBOARD_PASSWORD or not (good_user and good_pass):
        raise HTTPException(status_code=401, detail="Invalid dashboard credentials",
                            headers={"WWW-Authenticate": "Basic"})
    return credentials.username

def admin_telegram(update):
    message = update.get("message") or update.get("edited_message") or {}
    chat = message.get("chat") or {}
    sender = message.get("from") or {}
    return str(chat.get("id", "")) == str(ADMIN_ID) and str(sender.get("id", "")) == str(ADMIN_ID)

def parse_command(text: str):
    bits = (text or "").strip().split()
    if not bits:
        return "", []
    return bits[0].split("@")[0].lower(), bits[1:]

HELP = """SnapStreak Manager commands:
/start - show help
/add username - add a friend to your checklist
/remove username - remove a friend
/select username - include friend in daily checklist
/deselect username - exclude friend
/friends - list friends
/complete username - manually confirm today's Snap was sent
/pending username - mark today's item pending
/time HH:MM - set daily reminder time (24-hour)
/status - show today's checklist totals
/history - show recent sessions
/pause - pause daily reminders
/resume - resume daily reminders
/snap - send the common reminder image to this Telegram chat

This bot does not log in to Snapchat or send Snaps. You confirm Snapchat activity yourself."""

async def handle_command(text: str):
    command, args = parse_command(text)
    if command in ("/start", "/help"):
        await send_admin_message(HELP)
        return
    if command == "/add" and len(args) == 1:
        username = args[0].lstrip("@")
        with db() as conn:
            conn.execute("INSERT INTO friends(username) VALUES (%s) ON CONFLICT(username) DO NOTHING", (username,))
            conn.commit()
        log_event("friend_added", username)
        await send_admin_message(f"Added @{username} to your friend checklist.")
        return
    if command == "/remove" and len(args) == 1:
        username = args[0].lstrip("@")
        with db() as conn:
            conn.execute("DELETE FROM friends WHERE username=%s", (username,))
            conn.commit()
        log_event("friend_removed", username)
        await send_admin_message(f"Removed @{username}.")
        return
    if command in ("/select", "/deselect") and len(args) == 1:
        username = args[0].lstrip("@")
        selected = command == "/select"
        with db() as conn:
            cur = conn.execute("UPDATE friends SET selected=%s WHERE username=%s", (selected, username))
            conn.commit()
        await send_admin_message(("Selected " if selected else "Deselected ") + f"@{username}. Rows changed: {cur.rowcount}")
        return
    if command == "/friends":
        with db() as conn:
            rows = conn.execute("SELECT username, selected, manual_streak FROM friends ORDER BY username").fetchall()
        if not rows:
            await send_admin_message("No friends yet. Add one with /add username.")
        else:
            lines = [f"{'☑' if r['selected'] else '☐'} @{r['username']} | manually recorded streak: {r['manual_streak'] if r['manual_streak'] is not None else 'not set'}" for r in rows]
            await send_admin_message("Friends:\n" + "\n".join(lines))
        return
    if command in ("/complete", "/pending") and len(args) == 1:
        username = args[0].lstrip("@")
        result = "completed" if command == "/complete" else "pending"
        today = current_local_date()
        with db() as conn:
            session = conn.execute("SELECT id FROM sessions WHERE session_date=%s", (today,)).fetchone()
            if not session:
                cur = conn.execute(
                    "INSERT INTO sessions(session_date, scheduled_time, status) VALUES (%s,%s,'manual') "
                    "ON CONFLICT(session_date) DO UPDATE SET session_date=EXCLUDED.session_date RETURNING id",
                    (today, get_settings()["daily_time"]))
                session = cur.fetchone()
            cur = conn.execute(
                "INSERT INTO session_friends(session_id, username, result, confirmed_at) VALUES (%s,%s,%s,CASE WHEN %s='completed' THEN NOW() ELSE NULL END) "
                "ON CONFLICT(session_id, username) DO UPDATE SET result=EXCLUDED.result, confirmed_at=EXCLUDED.confirmed_at",
                (session["id"], username, result, result))
            conn.execute("UPDATE friends SET last_confirmed_date=CASE WHEN %s='completed' THEN %s ELSE last_confirmed_date END WHERE username=%s",
                         (result, today, username))
            conn.commit()
        log_event(f"friend_{result}", username)
        await refresh_session_counts(today)
        await send_admin_message(f"@{username} marked {result} for today. This is a manual confirmation.")
        return
    if command == "/time" and len(args) == 1:
        try:
            hour, minute = map(int, args[0].split(":"))
            if hour not in range(24) or minute not in range(60): raise ValueError()
        except Exception:
            await send_admin_message("Use /time HH:MM, for example /time 08:00")
            return
        with db() as conn:
            conn.execute("UPDATE settings SET daily_time=%s, updated_at=NOW() WHERE id=1", (f"{hour:02d}:{minute:02d}",))
            conn.commit()
        await send_admin_message(f"Daily reminder time set to {hour:02d}:{minute:02d} ({TIMEZONE}). Remember to update the GitHub Actions cron schedule to match.")
        return
    if command in ("/pause", "/resume"):
        enabled = command == "/resume"
        with db() as conn:
            conn.execute("UPDATE settings SET enabled=%s, updated_at=NOW() WHERE id=1", (enabled,))
            conn.commit()
        await send_admin_message("Daily reminders resumed." if enabled else "Daily reminders paused.")
        return
    if command == "/status":
        today = current_local_date()
        with db() as conn:
            s = conn.execute("SELECT * FROM sessions WHERE session_date=%s", (today,)).fetchone()
            selected = conn.execute("SELECT COUNT(*) AS n FROM friends WHERE selected=TRUE").fetchone()["n"]
            settings = conn.execute("SELECT * FROM settings WHERE id=1").fetchone()
            counts = conn.execute("SELECT result, COUNT(*) AS n FROM session_friends sf JOIN sessions s ON s.id=sf.session_id WHERE s.session_date=%s GROUP BY result", (today,)).fetchall()
        d = {r["result"]: r["n"] for r in counts}
        await send_admin_message(
            f"SnapStreak Manager status\nDate: {today}\nEnabled: {settings['enabled']}\nReminder: {settings['daily_time']} {settings['timezone']}\nSelected friends: {selected}\nManually completed: {d.get('completed',0)}\nFailed: {d.get('failed',0)}\nPending: {d.get('pending',0)}\nSession: {s['status'] if s else 'not started'}"
        )
        return
    if command == "/history":
        with db() as conn:
            rows = conn.execute("SELECT session_date,status,total_friends,completed_count,failed_count,pending_count FROM sessions ORDER BY session_date DESC LIMIT 10").fetchall()
        if not rows:
            await send_admin_message("No session history yet.")
        else:
            lines = [f"{r['session_date']}: {r['status']} | completed {r['completed_count']} / failed {r['failed_count']} / pending {r['pending_count']} (total {r['total_friends']})" for r in rows]
            await send_admin_message("Recent sessions:\n" + "\n".join(lines))
        return
    if command == "/snap":
        with db() as conn:
            row = conn.execute("SELECT reminder_image, reminder_image_name FROM settings WHERE id=1").fetchone()
        if not row or not row["reminder_image"]:
            await send_admin_message("No common reminder image uploaded yet. Upload it in the web dashboard.")
        else:
            await telegram("sendPhoto", data={"chat_id": ADMIN_ID, "caption": "Your saved common reminder image."},
                           files={"photo": (row["reminder_image_name"] or "reminder.png", io.BytesIO(bytes(row["reminder_image"])), "image/png")})
        return
    await send_admin_message("Unknown command. Send /start to see available commands.")

def refresh_session_counts(session_date):
    with db() as conn:
        session = conn.execute("SELECT id FROM sessions WHERE session_date=%s", (session_date,)).fetchone()
        if not session:
            return
        counts = conn.execute("SELECT result, COUNT(*) AS n FROM session_friends WHERE session_id=%s GROUP BY result", (session["id"],)).fetchall()
        d = {r["result"]: r["n"] for r in counts}
        total = conn.execute("SELECT COUNT(*) AS n FROM session_friends WHERE session_id=%s", (session["id"],)).fetchone()["n"]
        conn.execute("UPDATE sessions SET total_friends=%s, completed_count=%s, failed_count=%s, pending_count=%s WHERE id=%s",
                     (total, d.get("completed",0), d.get("failed",0), d.get("pending",0), session["id"]))
        conn.commit()

async def run_daily_session(force=False):
    settings = get_settings()
    now = datetime.now(TZ)
    today = now.date()
    if not settings["enabled"]:
        return {"ok": True, "message": "Reminders are paused."}
    if not force and now.strftime("%H:%M") < settings["daily_time"]:
        return {"ok": True, "message": "Scheduled time has not arrived yet."}
    with db() as conn:
        inserted = conn.execute(
            "INSERT INTO sessions(session_date, scheduled_time, status) VALUES (%s,%s,'starting') "
            "ON CONFLICT(session_date) DO NOTHING RETURNING id",
            (today, settings["daily_time"])
        ).fetchone()
        if not inserted:
            return {"ok": True, "message": "Today's reminder session already exists."}
        session_id = inserted["id"]
        friends = conn.execute("SELECT id,username FROM friends WHERE selected=TRUE ORDER BY username").fetchall()
        for friend in friends:
            conn.execute("INSERT INTO session_friends(session_id,friend_id,username,result) VALUES (%s,%s,%s,'pending')",
                         (session_id, friend["id"], friend["username"]))
        conn.execute("UPDATE sessions SET total_friends=%s,pending_count=%s WHERE id=%s",
                     (len(friends), len(friends), session_id))
        image_row = conn.execute("SELECT reminder_image,reminder_image_name FROM settings WHERE id=1").fetchone()
        conn.commit()
    friend_lines = "\n".join(f"☐ @{f['username']}" for f in friends) or "No selected friends yet."
    message = (f"🌅 Daily SnapStreak checklist\nDate: {today}\nScheduled time: {settings['daily_time']} {TIMEZONE}\n"
               f"Selected friends: {len(friends)}\n\n{friend_lines}\n\n"
               "Reminder only: send Snaps yourself in Snapchat, then mark each friend with /complete username or use the dashboard.")
    try:
        if image_row and image_row["reminder_image"]:
            await telegram("sendPhoto", data={"chat_id": ADMIN_ID, "caption": message},
                           files={"photo": (image_row["reminder_image_name"] or "reminder.png",
                                            io.BytesIO(bytes(image_row["reminder_image"])), "image/png")})
        else:
            await send_admin_message(message)
        with db() as conn:
            conn.execute("UPDATE sessions SET status='reminder_sent',finished_at=NOW() WHERE id=%s", (session_id,))
            conn.commit()
        log_event("daily_reminder_sent", f"{today}; friends={len(friends)}")
        return {"ok": True, "message": "Daily Telegram reminder sent.", "friends": len(friends)}
    except Exception as exc:
        log.exception("Daily reminder failed")
        with db() as conn:
            conn.execute("UPDATE sessions SET status='failed',finished_at=NOW() WHERE id=%s", (session_id,))
            conn.commit()
        raise

@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    if BOT_TOKEN and APP_BASE_URL and TELEGRAM_WEBHOOK_SECRET:
        try:
            await telegram("setWebhook", {
                "url": f"{APP_BASE_URL}/telegram/webhook",
                "secret_token": TELEGRAM_WEBHOOK_SECRET,
                "allowed_updates": '["message"]'
            })
            log.info("Telegram webhook configured")
        except Exception:
            log.exception("Could not configure Telegram webhook at startup")
    yield

app = FastAPI(title="SnapStreak Manager", version="1.0.0", lifespan=lifespan)

@app.get("/health")
def health():
    return {"ok": True, "service": "snapstreak-manager"}

@app.post("/telegram/webhook")
async def telegram_webhook(request: Request):
    supplied = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
    if not TELEGRAM_WEBHOOK_SECRET or not hmac.compare_digest(supplied, TELEGRAM_WEBHOOK_SECRET):
        raise HTTPException(status_code=403, detail="Invalid webhook secret")
    update = await request.json()
    if not admin_telegram(update):
        return {"ok": True, "ignored": True}
    message = update.get("message") or {}
    if message.get("text"):
        await handle_command(message["text"])
    return {"ok": True}

@app.post("/api/daily")
async def daily(request: Request):
    auth = request.headers.get("Authorization", "")
    expected = f"Bearer {CRON_SECRET}"
    if not CRON_SECRET or not hmac.compare_digest(auth, expected):
        raise HTTPException(status_code=403, detail="Forbidden")
    return await run_daily_session()

@app.get("/", response_class=HTMLResponse)
def dashboard(user=Depends(authorized_dashboard)):
    return HTMLResponse(DASHBOARD_HTML)

@app.get("/api/data")
def dashboard_data(user=Depends(authorized_dashboard)):
    today = current_local_date()
    with db() as conn:
        settings = conn.execute("SELECT daily_time,enabled,timezone,reminder_image_name FROM settings WHERE id=1").fetchone()
        friends = conn.execute("SELECT id,username,selected,manual_streak,last_confirmed_date FROM friends ORDER BY username").fetchall()
        session = conn.execute("SELECT * FROM sessions WHERE session_date=%s", (today,)).fetchone()
        records = []
        if session:
            records = conn.execute("SELECT username,result,confirmed_at FROM session_friends WHERE session_id=%s ORDER BY username", (session["id"],)).fetchall()
        history = conn.execute("SELECT session_date,status,total_friends,completed_count,failed_count,pending_count FROM sessions ORDER BY session_date DESC LIMIT 14").fetchall()
    return JSONResponse({"settings": settings, "friends": friends, "session": session, "records": records, "history": history})

@app.post("/api/friends")
def add_friend(username: str = Form(...), user=Depends(authorized_dashboard)):
    username = username.strip().lstrip("@")
    if not username or len(username) > 100:
        raise HTTPException(400, "Enter a valid username")
    with db() as conn:
        conn.execute("INSERT INTO friends(username) VALUES (%s) ON CONFLICT(username) DO NOTHING", (username,))
        conn.commit()
    log_event("friend_added", username)
    return RedirectResponse("/", status_code=303)

@app.post("/api/friends/{friend_id}/toggle")
def toggle_friend(friend_id: int, user=Depends(authorized_dashboard)):
    with db() as conn:
        conn.execute("UPDATE friends SET selected=NOT selected WHERE id=%s", (friend_id,))
        conn.commit()
    return RedirectResponse("/", status_code=303)

@app.post("/api/friends/{friend_id}/delete")
def delete_friend(friend_id: int, user=Depends(authorized_dashboard)):
    with db() as conn:
        conn.execute("DELETE FROM friends WHERE id=%s", (friend_id,))
        conn.commit()
    return RedirectResponse("/", status_code=303)

@app.post("/api/friends/{friend_id}/streak")
def update_streak(friend_id: int, manual_streak: Optional[int] = Form(None), user=Depends(authorized_dashboard)):
    if manual_streak is not None and manual_streak < 0:
        raise HTTPException(400, "Streak cannot be negative")
    with db() as conn:
        conn.execute("UPDATE friends SET manual_streak=%s WHERE id=%s", (manual_streak, friend_id))
        conn.commit()
    return RedirectResponse("/", status_code=303)

@app.post("/api/settings")
def update_settings(daily_time: str = Form(...), enabled: Optional[str] = Form(None), user=Depends(authorized_dashboard)):
    try:
        h, m = map(int, daily_time.split(":"))
        if h not in range(24) or m not in range(60): raise ValueError()
    except Exception:
        raise HTTPException(400, "Time must be HH:MM")
    with db() as conn:
        conn.execute("UPDATE settings SET daily_time=%s,enabled=%s,updated_at=NOW() WHERE id=1",
                     (f"{h:02d}:{m:02d}", enabled == "on"))
        conn.commit()
    return RedirectResponse("/", status_code=303)

@app.post("/api/image")
async def upload_image(image: UploadFile = File(...), user=Depends(authorized_dashboard)):
    content = await image.read()
    if not content or len(content) > 5 * 1024 * 1024:
        raise HTTPException(400, "Image must be between 1 byte and 5 MB")
    if image.content_type not in ("image/png", "image/jpeg", "image/webp"):
        raise HTTPException(400, "Upload PNG, JPEG or WEBP")
    with db() as conn:
        conn.execute("UPDATE settings SET reminder_image=%s,reminder_image_name=%s,updated_at=NOW() WHERE id=1",
                     (content, image.filename or "reminder-image",))
        conn.commit()
    return RedirectResponse("/", status_code=303)

@app.post("/api/records/{username}")
def update_record(username: str, result: str = Form(...), user=Depends(authorized_dashboard)):
    if result not in ("completed", "failed", "pending"):
        raise HTTPException(400, "Invalid result")
    today = current_local_date()
    settings = get_settings()
    with db() as conn:
        session = conn.execute("SELECT id FROM sessions WHERE session_date=%s", (today,)).fetchone()
        if not session:
            session = conn.execute(
                "INSERT INTO sessions(session_date,scheduled_time,status) VALUES (%s,%s,'manual') RETURNING id",
                (today, settings["daily_time"])).fetchone()
        conn.execute(
            "INSERT INTO session_friends(session_id,username,result,confirmed_at) VALUES (%s,%s,%s,CASE WHEN %s='completed' THEN NOW() ELSE NULL END) "
            "ON CONFLICT(session_id,username) DO UPDATE SET result=EXCLUDED.result,confirmed_at=EXCLUDED.confirmed_at",
            (session["id"], username, result, result))
        if result == "completed":
            conn.execute("UPDATE friends SET last_confirmed_date=%s WHERE username=%s", (today, username))
        conn.commit()
    refresh_session_counts(today)
    log_event(f"friend_{result}", username)
    return RedirectResponse("/", status_code=303)

DASHBOARD_HTML = r"""
<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>SnapStreak Manager</title>
<style>
:root{font-family:Inter,system-ui,Arial;color:#172033;background:#f4f6fb}*{box-sizing:border-box}
body{margin:0}.wrap{max-width:1100px;margin:auto;padding:28px 18px}.top{display:flex;justify-content:space-between;align-items:center;gap:12px;flex-wrap:wrap}
h1{margin:0;font-size:27px}.muted{color:#667085;font-size:13px}.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(160px,1fr));gap:12px;margin:22px 0}
.card{background:white;border:1px solid #e6e9f0;border-radius:14px;padding:17px;box-shadow:0 3px 12px #17203308}.num{font-size:30px;font-weight:750;margin-top:5px}
section{margin:16px 0}.sectionhead{display:flex;justify-content:space-between;align-items:center;gap:10px;flex-wrap:wrap}
input,button{font:inherit;padding:10px 12px;border-radius:9px;border:1px solid #d0d5dd}button{background:#172b4d;color:white;border:0;cursor:pointer}button.secondary{background:#e9edf5;color:#172033}button.danger{background:#b42318}
form.inline{display:inline-flex;gap:7px;align-items:center;flex-wrap:wrap}table{width:100%;border-collapse:collapse;background:white;border-radius:12px;overflow:hidden}
th,td{text-align:left;padding:11px;border-bottom:1px solid #edf0f4;font-size:14px}th{background:#f8f9fc;color:#667085}
.pill{display:inline-block;border-radius:99px;padding:4px 9px;background:#eef2f6;font-size:12px}.completed{background:#dcfae6;color:#067647}.failed{background:#fee4e2;color:#b42318}.pending{background:#fff1cc;color:#854a0e}
.panel{background:white;border:1px solid #e6e9f0;border-radius:14px;padding:18px;margin-top:14px}.actions{display:flex;gap:7px;flex-wrap:wrap}.note{background:#fff8e6;border:1px solid #f4d58d;padding:12px;border-radius:10px;color:#694b00;font-size:13px}
@media(max-width:600px){th,td{padding:8px;font-size:12px}.wrap{padding:18px 10px}}
</style></head><body><div class="wrap">
<div class="top"><div><h1>SnapStreak Manager</h1><div class="muted">Daily checklist and manually confirmed activity · Asia/Kolkata</div></div><button class="secondary" onclick="loadData()">Refresh dashboard</button></div>
<div class="note" style="margin-top:16px">This app sends reminders and records your confirmations. It does not log into Snapchat, send Snaps, or verify live streaks.</div>
<div class="grid">
<div class="card"><div class="muted">Selected friends</div><div class="num" id="total">—</div></div>
<div class="card"><div class="muted">Completed today</div><div class="num" id="completed">—</div></div>
<div class="card"><div class="muted">Failed today</div><div class="num" id="failed">—</div></div>
<div class="card"><div class="muted">Pending today</div><div class="num" id="pending">—</div></div>
</div>
<div class="panel"><div class="sectionhead"><h2>Daily schedule</h2><span id="enabledState" class="pill">—</span></div>
<form action="/api/settings" method="post" class="inline"><label>Reminder time <input type="time" name="daily_time" id="dailyTime" required></label>
<label><input type="checkbox" name="enabled" id="enabled" style="width:auto"> Enabled</label><button>Save schedule</button></form>
<p class="muted">After changing the time, update the GitHub Actions UTC cron schedule as described in README.md.</p></div>
<div class="panel"><h2>Common reminder image</h2><form action="/api/image" method="post" enctype="multipart/form-data" class="inline"><input type="file" name="image" accept="image/png,image/jpeg,image/webp" required><button>Upload image</button></form><p class="muted" id="imageName"></p></div>
<div class="panel"><div class="sectionhead"><h2>Friends</h2><form action="/api/friends" method="post" class="inline"><input name="username" placeholder="Snapchat username" required><button>Add friend</button></form></div>
<div style="overflow-x:auto"><table><thead><tr><th>Friend</th><th>Selected</th><th>Manual streak</th><th>Last confirmed</th><th>Actions</th></tr></thead><tbody id="friends"></tbody></table></div></div>
<div class="panel"><h2>Today's checklist</h2><div style="overflow-x:auto"><table><thead><tr><th>Friend</th><th>Status</th><th>Update status</th></tr></thead><tbody id="records"></tbody></table></div></div>
<div class="panel"><h2>Recent sessions</h2><div style="overflow-x:auto"><table><thead><tr><th>Date</th><th>Session</th><th>Total</th><th>Completed</th><th>Failed</th><th>Pending</th></tr></thead><tbody id="history"></tbody></table></div></div>
</div>
<script>
async function postForm(url,data){const body=new URLSearchParams(data);return fetch(url,{method:'POST',headers:{'Content-Type':'application/x-www-form-urlencoded'},body})}
function esc(s){return String(s??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]))}
async function loadData(){const r=await fetch('/api/data');if(!r.ok){alert('Could not load dashboard');return}const d=await r.json();
const f=d.friends||[], rec=d.records||[], hist=d.history||[], settings=d.settings;
document.getElementById('total').textContent=f.filter(x=>x.selected).length;
const counts={completed:0,failed:0,pending:0};rec.forEach(x=>counts[x.result]=(counts[x.result]||0)+1);
document.getElementById('completed').textContent=counts.completed;document.getElementById('failed').textContent=counts.failed;document.getElementById('pending').textContent=counts.pending;
document.getElementById('dailyTime').value=settings.daily_time;document.getElementById('enabled').checked=settings.enabled;
document.getElementById('enabledState').textContent=settings.enabled?'Reminders enabled':'Paused';
document.getElementById('imageName').textContent=settings.reminder_image_name?'Saved image: '+settings.reminder_image_name:'No image uploaded';
document.getElementById('friends').innerHTML=f.map(x=>`<tr><td>@${esc(x.username)}</td><td>${x.selected?'Yes':'No'}</td><td><form class="inline" onsubmit="event.preventDefault();postForm('/api/friends/${x.id}/streak',{manual_streak:this.manual_streak.value}).then(loadData)"><input name="manual_streak" type="number" min="0" placeholder="Set count" value="${x.manual_streak??''}" style="width:95px"><button class="secondary">Save</button></form></td><td>${esc(x.last_confirmed_date||'—')}</td><td><div class="actions"><form action="/api/friends/${x.id}/toggle" method="post"><button class="secondary">${x.selected?'Deselect':'Select'}</button></form><form action="/api/friends/${x.id}/delete" method="post"><button class="danger">Delete</button></form></div></td></tr>`).join('')||'<tr><td colspan="5">No friends added yet.</td></tr>';
document.getElementById('records').innerHTML=rec.map(x=>`<tr><td>@${esc(x.username)}</td><td><span class="pill ${x.result}">${x.result}</span></td><td><div class="actions"><button onclick="setResult('${encodeURIComponent(x.username)}','completed')">Completed</button><button class="danger" onclick="setResult('${encodeURIComponent(x.username)}','failed')">Failed</button><button class="secondary" onclick="setResult('${encodeURIComponent(x.username)}','pending')">Pending</button></div></td></tr>`).join('')||'<tr><td colspan="3">No session checklist yet. It appears after the daily reminder or first manual update.</td></tr>';
document.getElementById('history').innerHTML=hist.map(x=>`<tr><td>${esc(x.session_date)}</td><td>${esc(x.status)}</td><td>${x.total_friends}</td><td>${x.completed_count}</td><td>${x.failed_count}</td><td>${x.pending_count}</td></tr>`).join('')||'<tr><td colspan="6">No history yet.</td></tr>';
}
async function setResult(username,result){await postForm('/api/records/'+username,{result});loadData()}
loadData();
</script></body></html>
"""
