# -*- coding: utf-8 -*-
"""بوت المهام والتذكيرات الخاص بمروان — tasks/reminders bot (private, Egyptian Arabic).
Runs as a child process inside the islamic-bot Render service (started by start.py
when TASKS_BOT_TOKEN is set). PTB 21.6."""
import os, re, sqlite3, logging, random, calendar as pycal, time as _time
from datetime import datetime, timedelta, time as dtime
from zoneinfo import ZoneInfo

from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup, ReplyKeyboardMarkup
from telegram.ext import (Application, CommandHandler, MessageHandler,
                          CallbackQueryHandler, ContextTypes, filters)

log = logging.getLogger("tasks_bot")
logging.basicConfig(level=logging.INFO, format="%(asctime)s tasks %(message)s")
logging.getLogger("httpx").setLevel(logging.WARNING)  # keep the token out of request logs

TOKEN = os.environ.get("TASKS_BOT_TOKEN", "").strip()
DB = os.environ.get("TASKS_DB_PATH", "/tmp/tasks.db")
TZ = ZoneInfo("Africa/Cairo")

MAIN_KB = ReplyKeyboardMarkup([
    ["➕ مهمة جديدة", "🔔 تذكير جديد"],
    ["📝 مهامي", "⏰ التذكيرات"],
    ["🎯 أهدافي", "📊 إنجازاتي"],
    ["📅 التقويم"],
], resize_keyboard=True)

MOTIV = [
    "برافو عليك يا وحش 🔥 كده كده عاش!",
    "عاش يا بطل 💪 مهمة أقل في القايمة!",
    "شغل عالي 👏 كمل كده!",
    "إنت جامد 🚀 خلصتها زي الرجالة!",
    "ماشاء الله عليك ✨ استمر!",
    "واحدة اتشالت من على دماغك 😌 برافو!",
    "كده يا معلم ✅ إنت في الطريق الصح!",
    "إنجاز محترم 🏆 عاش!",
    "كل مهمة بتخلصها بتقربك من هدفك 🎯 برافو!",
    "تمام التمام 🌟 كمل!",
]

# ---------------- DB ----------------
def db():
    c = sqlite3.connect(DB); c.row_factory = sqlite3.Row; return c

def init_db():
    c = db()
    c.executescript("""
    CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v TEXT);
    CREATE TABLE IF NOT EXISTS tasks(
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      kind TEXT DEFAULT 'task',          -- task | reminder
      name TEXT NOT NULL,
      due_ts INTEGER,                    -- epoch UTC, NULL = بدون موعد
      recur TEXT DEFAULT 'none',         -- none | daily | weekly
      status TEXT DEFAULT 'pending',     -- pending | done
      created_ts INTEGER, done_ts INTEGER,
      alerted INTEGER DEFAULT 0, overdue_alerted INTEGER DEFAULT 0, user_id INTEGER);
    CREATE TABLE IF NOT EXISTS goals(
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      name TEXT NOT NULL, target INTEGER DEFAULT 1, progress INTEGER DEFAULT 0,
      period TEXT DEFAULT 'week',        -- week | month
      status TEXT DEFAULT 'active', created_ts INTEGER, user_id INTEGER);
    CREATE TABLE IF NOT EXISTS users(uid INTEGER PRIMARY KEY, name TEXT, joined_ts INTEGER);
    """)
    for t in ("tasks", "goals"):
        cols = [r["name"] for r in c.execute(f"PRAGMA table_info({t})")]
        if "user_id" not in cols:
            c.execute(f"ALTER TABLE {t} ADD COLUMN user_id INTEGER")
    o = c.execute("SELECT v FROM meta WHERE k='owner_id'").fetchone()
    if o:  # legacy rows belong to the owner
        c.execute("UPDATE tasks SET user_id=? WHERE user_id IS NULL", (int(o["v"]),))
        c.execute("UPDATE goals SET user_id=? WHERE user_id IS NULL", (int(o["v"]),))
        c.execute("INSERT OR IGNORE INTO users(uid,name,joined_ts) VALUES(?,?,?)", (int(o["v"]), "", int(_time.time())))
    c.execute("CREATE INDEX IF NOT EXISTS ix_tasks_user ON tasks(user_id, status)")
    c.execute("CREATE INDEX IF NOT EXISTS ix_goals_user ON goals(user_id)")
    c.commit(); c.close()

def get_meta(k):
    c = db(); r = c.execute("SELECT v FROM meta WHERE k=?", (k,)).fetchone(); c.close()
    return r["v"] if r else None

def set_meta(k, v):
    c = db(); c.execute("INSERT OR REPLACE INTO meta(k,v) VALUES(?,?)", (k, str(v)))
    c.commit(); c.close()

def add_task(uid, name, due_ts, recur="none", kind="task"):
    c = db()
    cur = c.execute("INSERT INTO tasks(kind,name,due_ts,recur,created_ts,user_id) VALUES(?,?,?,?,?,?)",
                    (kind, name, due_ts, recur, int(now_utc()), uid))
    i = cur.lastrowid; c.commit(); c.close(); return i

def get_task(uid, i):
    c = db(); r = c.execute("SELECT * FROM tasks WHERE id=? AND user_id=?", (i, uid)).fetchone(); c.close(); return r

def now_utc(): return _time.time()

# ---------------- Arabic natural-language parsing ----------------
AR_MONTHS = ["يناير","فبراير","مارس","أبريل","مايو","يونيو","يوليو","أغسطس","سبتمبر","أكتوبر","نوفمبر","ديسمبر"]
WEEKDAYS = {"السبت":5,"الاحد":6,"الحد":6,"الاتنين":0,"التنين":0,"التلات":1,"التلت":1,"الثلاثاء":1,"التلاتاء":1,
            "الاربع":2,"الاربعاء":2,"الخميس":3,"الجمعه":4,"الجمعة":4}

def norm(t):
    t = t.replace("أ","ا").replace("إ","ا").replace("آ","ا").replace("ى","ا").replace("ئ","ي")
    return t

def parse_natural(text):
    """Parse 'فكرني بكره اذاكر الساعه 8' → (title, due_dt, recur) or None."""
    t = norm(text.strip())
    low = t
    m = re.match(r"^(فكرني|فكريني|ذكرني|ذكريني|فكرتي)\b\s*", low)
    is_rem = bool(m)
    body = low[m.end():] if m else low
    now = datetime.now(TZ)

    # relative: بعد ساعة / كمان ساعتين / بعد نص ساعه
    rel = re.search(r"(?:بعد|كمان|علي بعد)\s+(ربع|نص|تلت)?\s*(ساع[هة]|ساعتين|\d+\s*ساع[هة]|\d+\s*دقيق[هة]|\d+\s*دقايق|دقيق[هة]|دقايق)", body)
    if rel:
        q = rel.group(1); u = rel.group(2)
        if u.startswith("ساعتين"): mins = 120
        elif u.startswith("ساع"):
            mins = {"ربع":15, "نص":30, "تلت":20}.get(q, 60)
        else:
            n = re.search(r"\d+", u)
            mins = int(n.group()) if n else ({"ربع":15,"نص":30,"تلت":20}.get(q, 15))
            if "دق" in u and n: mins = int(n.group())
        due = now + timedelta(minutes=mins)
        title = (body[:rel.start()] + body[rel.end():]).strip()
        title = re.sub(r"^(ان|اني|انا)\s+", "", title).strip() or "تذكير"
        return title, due, "none"

    day = None
    for w, d in [("بعد بكره",2),("بعد بكرة",2),("النهارده",0),("النهاردة",0),("اليوم",0),("بكره",1),("بكرة",1),("غدا",1)]:
        if w in body:
            day = d; body = body.replace(w, " "); break
    if day is None:
        for w, wd in WEEKDAYS.items():
            if w in body:
                delta = (wd - now.weekday()) % 7
                day = delta if delta else (0 if "النهارده" in low else 7)
                body = re.sub(r"(يوم\s*)?" + re.escape(w), " ", body); break

    tm = re.search(r"الساع[هة]\s*(\d{1,2})(?:[:\.](\d{1,2}))?", body)
    hour = minute = None
    if tm:
        hour = int(tm.group(1)); minute = int(tm.group(2) or 0)
        tail = body[tm.end():tm.end()+14]
        pm_words = ("مساء","بالليل","الليل","العشيه","العشاء","المغرب","العصر","بليل")
        am_words = ("صباحا","الصبح","الفجر")
        noon_words = ("الظهر","الضهر","الضهرية")
        if any(w in tail for w in pm_words): hour = 0 if hour == 12 else (hour + 12 if hour < 12 else hour)
        elif any(w in tail for w in noon_words): hour = 12 if hour == 12 else (hour + 12 if hour < 5 else hour)
        elif any(w in tail for w in am_words): hour = 0 if hour == 12 else hour
        elif hour < 12: hour += 12  # المصري بيقولها غالبا بالعشية
        if hour >= 24: hour -= 12
        body = body[:tm.start()] + body[tm.end():]
        body = re.sub(r"(صباحا|مساء|بالليل|الصبح|الفجر|الظهر|الضهر|العصر|المغرب|العشيه|العشاء|بليل)", " ", body)

    if day is None and hour is None:
        if not is_rem:
            return None
        return (re.sub(r"^(ان|اني|انا)\s+", "", body).strip() or "تذكير",
                (now + timedelta(days=1)).replace(hour=9, minute=0, second=0), "none")
    if hour is None and not is_rem and tm is None:
        return None  # نص عادي فيه كلمة يوم من غير طلب واضح — مش تذكير
    if hour is None and day == 0 and now.hour >= 9:
        hour = 21  # «اليوم» من غير ساعة والصبح عدى → ٩ مساء
    if day is None:
        cand = now.replace(hour=hour or 9, minute=minute or 0, second=0)
        day = 0 if cand > now else 1
    due = (now + timedelta(days=day)).replace(hour=hour if hour is not None else 9,
                                              minute=minute or 0, second=0)
    title = re.sub(r"^(ان|اني|انا)\s+", "", body).strip()
    title = re.sub(r"\s+", " ", title).strip(" ،.،-") or "تذكير"
    return title, due, "none"

def fmt_due(ts):
    d = datetime.fromtimestamp(ts, TZ)
    days = ["الاتنين","التلات","الاربع","الخميس","الجمعه","السبت","الحد"]
    h = d.hour; suff = "ص" if h < 12 else "م"; h12 = h % 12 or 12
    return f"{days[d.weekday()]} {d.day} {AR_MONTHS[d.month-1]} الساعة {h12}:{d.minute:02d} {suff}"

# ---------------- UI builders ----------------
def tasks_kb(rows):
    kb = []
    for r in rows:
        line = f"{'✅' if r['status']=='done' else '⏳'} {r['name']}"
        if r["due_ts"]: line += f" — {fmt_due(r['due_ts'])}"
        kb.append([InlineKeyboardButton(line, callback_data="noop")])
        if r["status"] == "pending":
            kb.append([InlineKeyboardButton("✅ خلصت", callback_data=f"d:{r['id']}"),
                       InlineKeyboardButton("⏳ لسه", callback_data=f"s:{r['id']}"),
                       InlineKeyboardButton("🗑", callback_data=f"x:{r['id']}")])
    return InlineKeyboardMarkup(kb) if kb else None

def list_msg(uid, kind):
    c = db()
    rows = c.execute("SELECT * FROM tasks WHERE user_id=? AND kind=? AND status='pending' ORDER BY due_ts IS NULL, due_ts LIMIT 20",
                     (uid, kind)).fetchall()
    c.close()
    label = "مهامك اللي لسه مخلصتهاش 📝" if kind == "task" else "تذكيراتك الجاية ⏰"
    if not rows:
        return ("مفيش مهام لسه 🎉 اضغط ➕ مهمة جديدة" if kind == "task"
                else "مفيش تذكيرات جاية 😌"), None
    return f"{label} ({len(rows)}):", tasks_kb(rows)

def today_text(uid):
    c = db()
    start = datetime.now(TZ).replace(hour=0, minute=0, second=0, microsecond=0)
    end = start + timedelta(days=1)
    rows = c.execute("SELECT * FROM tasks WHERE user_id=? AND due_ts>=? AND due_ts<? ORDER BY due_ts",
                     (uid, int(start.timestamp()), int(end.timestamp()))).fetchall()
    c.close()
    if not rows: return "📌 مهام اليوم: مفيش حاجة النهارده 😌"
    lines = ["📌 مهام اليوم:"]
    for r in rows:
        st = "✅ خلصت" if r["status"] == "done" else "⏳ لسه"
        t = datetime.fromtimestamp(r["due_ts"], TZ)
        h = t.hour; suff = "ص" if h < 12 else "م"
        lines.append(f"• {r['name']} — {t.hour%12 or 12}:{t.minute:02d} {suff} [{st}]")
    return "\n".join(lines)

def goals_msg(uid):
    c = db()
    rows = c.execute("SELECT * FROM goals WHERE user_id=? AND status='active'", (uid,)).fetchall()
    c.close()
    kb = []
    if not rows:
        kb.append([InlineKeyboardButton("➕ هدف جديد", callback_data="gnew")])
        return "🎯 لسه مفيش أهداف. حدد هدف أسبوعي أو شهري وراقب تقدمك!", InlineKeyboardMarkup(kb)
    lines = ["🎯 أهدافك:"]
    for g in rows:
        p = min(g["progress"], g["target"]); filled = int(10 * p / g["target"]) if g["target"] else 10
        bar = "🟩" * filled + "⬜" * (10 - filled)
        per = "أسبوعي" if g["period"] == "week" else "شهري"
        lines.append(f"• {g['name']} ({per})\n{bar} {p}/{g['target']}")
        kb.append([InlineKeyboardButton(f"➕ تقدم في «{g['name'][:15]}»", callback_data=f"g+:{g['id']}"),
                   InlineKeyboardButton("🗑", callback_data=f"gx:{g['id']}")])
    kb.append([InlineKeyboardButton("➕ هدف جديد", callback_data="gnew")])
    return "\n".join(lines), InlineKeyboardMarkup(kb)

def stats_msg(uid):
    c = db(); now = datetime.now(TZ)
    day0 = int(now.replace(hour=0, minute=0, second=0, microsecond=0).timestamp())
    week0 = int((now - timedelta(days=now.weekday())).replace(hour=0, minute=0, second=0, microsecond=0).timestamp())
    mon0 = int(now.replace(day=1, hour=0, minute=0, second=0, microsecond=0).timestamp())
    td = c.execute("SELECT COUNT(*) n FROM tasks WHERE status='done' AND user_id=? AND done_ts>=?", (uid, day0,)).fetchone()["n"]
    wk = c.execute("SELECT COUNT(*) n FROM tasks WHERE status='done' AND user_id=? AND done_ts>=?", (uid, week0,)).fetchone()["n"]
    mo = c.execute("SELECT COUNT(*) n FROM tasks WHERE status='done' AND user_id=? AND done_ts>=?", (uid, mon0,)).fetchone()["n"]
    tot = c.execute("SELECT COUNT(*) n FROM tasks WHERE status='done' AND user_id=?", (uid,)).fetchone()["n"]
    pend = c.execute("SELECT COUNT(*) n FROM tasks WHERE status='pending' AND user_id=?", (uid,)).fetchone()["n"]
    c.close()
    return (f"📊 إنجازاتك:\n\nاليوم: {td} ✅\nالأسبوع ده: {wk} ✅\nالشهر ده: {mo} ✅\n"
            f"المجموع كله: {tot} 🏆\nلسه مخلصتهاش: {pend} ⏳\n\n{random.choice(MOTIV) if td else 'يلا بينا نخلص أول مهمة 💪'}")

def cal_kb(uid, year, month):
    c = db()
    start = datetime(year, month, 1, tzinfo=TZ)
    end = (datetime(year + (month == 12), month % 12 + 1, 1, tzinfo=TZ))
    rows = c.execute("SELECT due_ts FROM tasks WHERE user_id=? AND due_ts>=? AND due_ts<?",
                     (uid, int(start.timestamp()), int(end.timestamp()))).fetchall()
    c.close()
    counts = {}
    for r in rows:
        d = datetime.fromtimestamp(r["due_ts"], TZ).day
        counts[d] = counts.get(d, 0) + 1
    kb = [[InlineKeyboardButton(f"📆 {AR_MONTHS[month-1]} {year}", callback_data="noop")]]
    kb.append([InlineKeyboardButton(d, callback_data="noop") for d in ["س","ح","ن","ت","ر","خ","ج"]])
    pycal.setfirstweekday(pycal.SATURDAY)
    for week in pycal.monthcalendar(year, month):
        row = []
        for d in week:
            if d == 0: row.append(InlineKeyboardButton(" ", callback_data="noop"))
            else:
                lbl = str(d) + (f"•{counts[d]}" if d in counts else "")
                row.append(InlineKeyboardButton(lbl, callback_data=f"day:{year}-{month:02d}-{d:02d}"))
        kb.append(row)
    pm, py = (month - 1 or 12), (year - 1 if month == 1 else year)
    nm, ny = (month % 12 + 1), (year + 1 if month == 12 else year)
    kb.append([InlineKeyboardButton("‹ السابق", callback_data=f"cal:{py}-{pm:02d}"),
               InlineKeyboardButton("التالي ›", callback_data=f"cal:{ny}-{nm:02d}")])
    return InlineKeyboardMarkup(kb)

def day_msg(uid, ds):
    y, m, d = map(int, ds.split("-"))
    start = datetime(y, m, d, tzinfo=TZ); end = start + timedelta(days=1)
    c = db()
    rows = c.execute("SELECT * FROM tasks WHERE user_id=? AND due_ts>=? AND due_ts<? ORDER BY due_ts",
                     (uid, int(start.timestamp()), int(end.timestamp()))).fetchall()
    c.close()
    if not rows: return f"📅 {d} {AR_MONTHS[m-1]}: مفيش مهام", None
    return f"📅 مهام {d} {AR_MONTHS[m-1]}:", tasks_kb(rows)

# ---------------- flows ----------------
def date_kb():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("اليوم", callback_data="dt:0"),
         InlineKeyboardButton("بكره", callback_data="dt:1"),
         InlineKeyboardButton("بعد بكره", callback_data="dt:2")],
        [InlineKeyboardButton("السبت", callback_data="dw:5"), InlineKeyboardButton("الحد", callback_data="dw:6"),
         InlineKeyboardButton("الاتنين", callback_data="dw:0"), InlineKeyboardButton("التلات", callback_data="dw:1")],
        [InlineKeyboardButton("الاربع", callback_data="dw:2"), InlineKeyboardButton("الخميس", callback_data="dw:3"),
         InlineKeyboardButton("الجمعه", callback_data="dw:4")],
    ])

def time_kb():
    hrs = [(6,"ص"),(8,"ص"),(10,"ص"),(12,"ظ"),(2,"م"),(4,"م"),(6,"م"),(8,"م"),(9,"م"),(10,"م"),(11,"م"),(12,"نص الليل")]
    kb, row = [], []
    for h, s in hrs:
        row.append(InlineKeyboardButton(f"{h} {s}", callback_data=f"tm:{h if s in('ص',) else (h+12 if h!=12 else (12 if s=='ظ' else 0))}"))
        if len(row) == 4: kb.append(row); row = []
    if row: kb.append(row)
    return InlineKeyboardMarkup(kb)

def rec_kb():
    return InlineKeyboardMarkup([[
        InlineKeyboardButton("مرة واحدة", callback_data="rc:none"),
        InlineKeyboardButton("كل يوم 🔁", callback_data="rc:daily"),
        InlineKeyboardButton("كل أسبوع 🔁", callback_data="rc:weekly")]])

# ---------------- auth ----------------
def owner_ok(update: Update):
    """Open to everyone: registers the user and returns True. All data is keyed by the Telegram user id."""
    u = update.effective_user
    if u is None or u.is_bot: return False
    c = db()
    if c.execute("SELECT v FROM meta WHERE k='owner_id'").fetchone() is None:
        c.execute("INSERT OR REPLACE INTO meta(k,v) VALUES('owner_id',?)", (str(u.id),))
        c.execute("INSERT OR REPLACE INTO meta(k,v) VALUES('owner_name',?)", (u.first_name or "",))
    c.execute("INSERT OR IGNORE INTO users(uid,name,joined_ts) VALUES(?,?,?)", (u.id, u.first_name or "", int(now_utc())))
    c.commit(); c.close()
    return True

def is_admin(update: Update):
    u = update.effective_user
    return u is not None and str(u.id) == get_meta("owner_id")

def U(update: Update): return update.effective_user.id

async def guard(update: Update):
    await update.effective_message.reply_text("🔒 مش متاح.")

# ---------------- handlers ----------------
async def start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not owner_ok(update):
        await guard(update); return
    await update.message.reply_text(
        "أهلا بيك في بوت المهام بتاعك 🤖✨\n\n"
        "• ➕ مهمة جديدة: اسم + ميعاد وهفتكرك فيه\n"
        "• 🔔 أو اكتبلي عادي: «فكرني بكره اذاكر الساعه 8»\n"
        "• ✅ خلصت / ⏳ لسه مع كل تنبيه\n"
        "• 🎯 أهداف أسبوعية وشهرية، 📅 تقويم، 📊 تقرير يومي، 🌙 ملخص قبل النوم\n\n"
        + today_text(U(update)), reply_markup=MAIN_KB)

async def on_text(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not owner_ok(update):
        await guard(update); return
    txt = update.message.text.strip()
    state = ctx.user_data.get("awaiting")

    if state in ("task_name", "reminder_name"):
        ctx.user_data["new_name"] = txt
        ctx.user_data["new_kind"] = "task" if state == "task_name" else "reminder"
        ctx.user_data["awaiting"] = "task_date"
        await update.message.reply_text(f"تمام ✅ «{txt}»\n📅 عايزها امتى؟", reply_markup=date_kb())
        return
    if state == "goal_name":
        ctx.user_data["goal_name"] = txt; ctx.user_data["awaiting"] = "goal_target"
        await update.message.reply_text("🎯 الهدف ده هيتقاس بكام مرة؟ اكتب رقم (مثلا 5)")
        return
    if state == "goal_target":
        n = re.search(r"\d+", txt)
        if not n:
            await update.message.reply_text("اكتب رقم بس 🙏"); return
        ctx.user_data["goal_target"] = int(n.group()); ctx.user_data["awaiting"] = "goal_period"
        await update.message.reply_text("الهدف ده:", reply_markup=InlineKeyboardMarkup([[
            InlineKeyboardButton("أسبوعي 🗓", callback_data="gp:week"),
            InlineKeyboardButton("شهري 📆", callback_data="gp:month")]]))
        return

    if txt == "➕ مهمة جديدة":
        ctx.user_data["awaiting"] = "task_name"
        await update.message.reply_text("📝 اكتب اسم المهمة:"); return
    if txt == "🔔 تذكير جديد":
        ctx.user_data["awaiting"] = "reminder_name"
        await update.message.reply_text("🔔 عايز أفتكرك بإيه؟ اكتب الكلام:"); return
    if txt == "📝 مهامي":
        m, kb = list_msg(U(update), "task"); await update.message.reply_text(m, reply_markup=kb); return
    if txt == "⏰ التذكيرات":
        m, kb = list_msg(U(update), "reminder"); await update.message.reply_text(m, reply_markup=kb); return
    if txt == "🎯 أهدافي":
        m, kb = goals_msg(U(update)); await update.message.reply_text(m, reply_markup=kb); return
    if txt == "📊 إنجازاتي":
        await update.message.reply_text(stats_msg(U(update))); return
    if txt == "📅 التقويم":
        n = datetime.now(TZ)
        await update.message.reply_text("📅 التقويم الشهري:", reply_markup=cal_kb(U(update), n.year, n.month)); return

    # natural language: فكرني ...
    parsed = parse_natural(txt)
    if parsed:
        title, due, rec = parsed
        kind = "reminder" if re.match(r"^(فكرني|فكريني|ذكرني|ذكريني)", norm(txt)) else "task"
        i = add_task(U(update), title, int(due.timestamp()), rec, kind)
        await update.message.reply_text(
            f"تمام ✅ سجلتها!\n{'🔔' if kind=='reminder' else '📝'} {title}\n⏰ {fmt_due(int(due.timestamp()))}\nهنبهك في معادها 👌",
            reply_markup=MAIN_KB)
        return
    await update.message.reply_text(
        "مش فاهم قصدك 🤔\n• اكتب «فكرني بكره اعمل كذا الساعه 8»\n• أو استخدم الأزرار تحت 👇",
        reply_markup=MAIN_KB)

async def on_cb(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    if not owner_ok(update):
        await q.answer("🔒 خاص بصاحبه", show_alert=True); return
    data = q.data or ""
    await q.answer()

    if data == "noop": return

    if data.startswith("dt:") or data.startswith("dw:"):
        day = int(data[3:])
        if data.startswith("dw:"):
            wd = day; now = datetime.now(TZ)
            day = (wd - now.weekday()) % 7 or 7
        ctx.user_data["new_day"] = day; ctx.user_data["awaiting"] = "task_time"
        await q.edit_message_text("⏰ الساعة كام؟", reply_markup=time_kb()); return

    if data.startswith("tm:"):
        h = int(data[3:]); day = ctx.user_data.get("new_day", 0)
        due = (datetime.now(TZ) + timedelta(days=day)).replace(hour=h, minute=0, second=0)
        ctx.user_data["new_due"] = int(due.timestamp()); ctx.user_data["awaiting"] = "task_rec"
        await q.edit_message_text(f"⏰ {fmt_due(int(due.timestamp()))}\n🔁 تتكرر؟", reply_markup=rec_kb()); return

    if data.startswith("rc:"):
        rec = data[3:]
        name = ctx.user_data.get("new_name", "مهمة")
        kind = ctx.user_data.get("new_kind", "task")
        due = ctx.user_data.get("new_due")
        add_task(U(update), name, due, rec, kind)
        ctx.user_data.clear()
        rtxt = {"none":"", "daily":"\n🔁 بتتكرر كل يوم", "weekly":"\n🔁 بتتكرر كل أسبوع"}[rec]
        await q.edit_message_text(f"تمام ✅ اتحفظت!\n📝 {name}\n⏰ {fmt_due(due)}{rtxt}")
        await q.message.reply_text(today_text(U(update)), reply_markup=MAIN_KB); return

    if data.startswith("d:"):
        i = int(data[2:]); r = get_task(U(update), i)
        if not r: await q.edit_message_text("المهمة دي مش موجودة 🤷"); return
        c = db(); c.execute("UPDATE tasks SET status='done', done_ts=? WHERE id=? AND user_id=?", (int(now_utc()), i, U(update)))
        c.commit(); c.close()
        if r["recur"] != "none" and r["due_ts"]:
            step = timedelta(days=1 if r["recur"] == "daily" else 7)
            nxt = datetime.fromtimestamp(r["due_ts"], TZ) + step
            while nxt.timestamp() < now_utc(): nxt += step
            add_task(U(update), r["name"], int(nxt.timestamp()), r["recur"], r["kind"])
        await q.edit_message_text(f"✅ خلصت: {r['name']}")
        await q.message.reply_text(random.choice(MOTIV))
        # progress in active goals? manual only
        return

    if data.startswith("s:"):
        i = int(data[2:])
        await q.edit_message_text("⏳ أجله قد إيه؟", reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("ربع ساعة", callback_data=f"z:{i}:15"),
             InlineKeyboardButton("ساعة", callback_data=f"z:{i}:60"),
             InlineKeyboardButton("٣ ساعات", callback_data=f"z:{i}:180")],
            [InlineKeyboardButton("بكره ٩ الصبح 🌅", callback_data=f"z:{i}:tom")]]))
        return

    if data.startswith("z:"):
        _, i, v = data.split(":"); i = int(i)
        if v == "tom":
            due = (datetime.now(TZ) + timedelta(days=1)).replace(hour=9, minute=0, second=0)
        else:
            due = datetime.fromtimestamp(now_utc(), TZ) + timedelta(minutes=int(v))
        c = db()
        c.execute("UPDATE tasks SET due_ts=?, alerted=0, overdue_alerted=0 WHERE id=? AND user_id=?", (int(due.timestamp()), i, U(update)))
        c.commit(); c.close()
        await q.edit_message_text(f"⏳ اتأجلت لـ {fmt_due(int(due.timestamp()))} 👌"); return

    if data.startswith("x:"):
        i = int(data[2:]); r = get_task(U(update), i)
        if not r: await q.edit_message_text("المهمة دي مش موجودة 🤷"); return
        c = db(); c.execute("DELETE FROM tasks WHERE id=? AND user_id=?", (i, U(update))); c.commit(); c.close()
        await q.edit_message_text(f"🗑 اتمسحت: {r['name'] if r else ''}"); return

    if data == "gnew":
        ctx.user_data["awaiting"] = "goal_name"
        await q.message.reply_text("🎯 اكتب اسم الهدف (مثلا: أذاكر ٥ مرات):"); return

    if data.startswith("gp:"):
        per = data[3:]
        c = db()
        c.execute("INSERT INTO goals(name,target,period,created_ts,user_id) VALUES(?,?,?,?,?)",
                  (ctx.user_data.get("goal_name", "هدف"), ctx.user_data.get("goal_target", 1), per, int(now_utc()), U(update)))
        c.commit(); c.close(); ctx.user_data.clear()
        m, kb = goals_msg(U(update)); await q.edit_message_text(f"تمام ✅ الهدف اتحفظ!\n\n{m}", reply_markup=kb); return

    if data.startswith("g+:"):
        i = int(data[3:])
        c = db()
        c.execute("UPDATE goals SET progress=progress+1 WHERE id=? AND user_id=?", (i, U(update)))
        g = c.execute("SELECT * FROM goals WHERE id=? AND user_id=?", (i, U(update))).fetchone()
        if g and g["progress"] >= g["target"]:
            c.execute("UPDATE goals SET status='done' WHERE id=? AND user_id=?", (i, U(update)))
        c.commit(); c.close()
        if g and g["progress"] >= g["target"]:
            await q.edit_message_text(f"🏆 مبروووك! خلصت هدف «{g['name']}» كامل!\n{random.choice(MOTIV)}")
        else:
            m, kb = goals_msg(U(update)); await q.edit_message_text(m, reply_markup=kb)
        return

    if data.startswith("gx:"):
        i = int(data[3:])
        c = db(); c.execute("DELETE FROM goals WHERE id=? AND user_id=?", (i, U(update))); c.commit(); c.close()
        m, kb = goals_msg(U(update)); await q.edit_message_text(m, reply_markup=kb); return

    if data.startswith("cal:"):
        y, m = map(int, data[4:].split("-"))
        await q.edit_message_text("📅 التقويم الشهري:", reply_markup=cal_kb(U(update), y, m)); return

    if data.startswith("day:"):
        m, kb = day_msg(U(update), data[4:])
        await q.edit_message_text(m, reply_markup=kb); return

# ---------------- jobs ----------------
async def tick(ctx: ContextTypes.DEFAULT_TYPE):
    now = now_utc()
    c = db()
    due = c.execute("SELECT * FROM tasks WHERE status='pending' AND due_ts IS NOT NULL AND due_ts<=? AND alerted=0 AND user_id IS NOT NULL",
                    (now,)).fetchall()
    for r in due:
        kb = InlineKeyboardMarkup([[
            InlineKeyboardButton("✅ خلصت", callback_data=f"d:{r['id']}"),
            InlineKeyboardButton("⏳ لسه", callback_data=f"s:{r['id']}")]])
        emo = "🔔" if r["kind"] == "reminder" else "⏰"
        try:
            await ctx.bot.send_message(r["user_id"], f"{emo} جه الوقت!\n\n📝 {r['name']}\nخلصتها؟ 👇", reply_markup=kb)
        except Exception as e:
            log.info("alert send error: %s", e)
        c.execute("UPDATE tasks SET alerted=1 WHERE id=?", (r["id"],))
    over = c.execute("""SELECT * FROM tasks WHERE status='pending' AND due_ts IS NOT NULL AND user_id IS NOT NULL
                        AND due_ts<? AND overdue_alerted=0""", (now - 2 * 3600,)).fetchall()
    for r in over:
        kb = InlineKeyboardMarkup([[
            InlineKeyboardButton("✅ خلصت دلوقتي", callback_data=f"d:{r['id']}"),
            InlineKeyboardButton("⏳ أجلها", callback_data=f"s:{r['id']}"),
            InlineKeyboardButton("🗑 امسحها", callback_data=f"x:{r['id']}")]])
        try:
            await ctx.bot.send_message(r["user_id"],
                f"🚨 المهمة «{r['name']}» عدى ميعادها ولسه مخلصتهاش!\nيلا لسه في وقت 💪", reply_markup=kb)
        except Exception as e:
            log.info("overdue send error: %s", e)
        c.execute("UPDATE tasks SET overdue_alerted=1 WHERE id=?", (r["id"],))
    c.commit(); c.close()

def _report(uid, kind):
    now = datetime.now(TZ)
    start = int(now.replace(hour=0, minute=0, second=0, microsecond=0).timestamp())
    end = int((datetime.fromtimestamp(start, TZ) + timedelta(days=1)).timestamp())
    c = db()
    rows = c.execute("SELECT * FROM tasks WHERE user_id=? AND due_ts>=? AND due_ts<?", (uid, start, end)).fetchall()
    late = c.execute("SELECT COUNT(*) n FROM tasks WHERE user_id=? AND status='pending' AND due_ts<?", (uid, start)).fetchone()["n"]
    c.close()
    done = [r for r in rows if r["status"] == "done"]; pend = [r for r in rows if r["status"] == "pending"]
    if kind == "daily":
        msg = f"📊 تقرير اليوم:\n\n✅ خلصت: {len(done)}\n⏳ لسه: {len(pend)}"
        if pend: msg += "\n\nلسه عليك:\n" + "\n".join(f"• {r['name']}" for r in pend)
        if late: msg += f"\n\n🚨 ومتأخرات من أيام فاتت: {late}"
        msg += "\n\n" + (random.choice(MOTIV) if done and not pend else "لسه في وقت تلحق باقي المهام 💪")
    else:
        msg = f"🌙 ملخص قبل النوم:\n\nاليوم خلصت {len(done)} ✅ وفاضل {len(pend)} ⏳"
        if pend: msg += "\n\nالمتبقي:\n" + "\n".join(f"• {r['name']}" for r in pend)
        msg += "\n\nتصبح على خير 😴 بكره يوم جديد 🌅"
    return msg

def _active_users():
    c = db()
    ids = [r["uid"] for r in c.execute("SELECT uid FROM users")]
    c.close(); return ids

async def daily_report(ctx: ContextTypes.DEFAULT_TYPE):
    for uid in _active_users():  # each user gets only their own report
        try: await ctx.bot.send_message(uid, _report(uid, "daily"))
        except Exception as e: log.info("daily report error: %s", e)

async def bedtime(ctx: ContextTypes.DEFAULT_TYPE):
    for uid in _active_users():
        try: await ctx.bot.send_message(uid, _report(uid, "bedtime"))
        except Exception as e: log.info("bedtime error: %s", e)

# ---------------- slash commands ----------------
COMMANDS = [
    ("start", "ابدأ وشوف مهام النهارده"),
    ("help", "قايمة الأوامر"),
    ("tasks", "مهامي اللي لسه"),
    ("add", "إضافة مهمة (/add اذاكر بكره الساعه 8)"),
    ("reminders", "التذكيرات الجاية"),
    ("goals", "أهدافي"),
    ("calendar", "التقويم الشهري"),
    ("stats", "إنجازاتي"),
    ("report", "تقرير اليوم"),
]

async def cmd_help(update, ctx):
    if not owner_ok(update): await guard(update); return
    await update.message.reply_text("📖 الأوامر:\n\n" + "\n".join(f"/{c} — {d}" for c, d in COMMANDS), reply_markup=MAIN_KB)

async def cmd_tasks(update, ctx):
    if not owner_ok(update): await guard(update); return
    m, kb = list_msg(U(update), "task"); await update.message.reply_text(m, reply_markup=kb)

async def cmd_reminders(update, ctx):
    if not owner_ok(update): await guard(update); return
    m, kb = list_msg(U(update), "reminder"); await update.message.reply_text(m, reply_markup=kb)

async def cmd_goals(update, ctx):
    if not owner_ok(update): await guard(update); return
    m, kb = goals_msg(U(update)); await update.message.reply_text(m, reply_markup=kb)

async def cmd_stats(update, ctx):
    if not owner_ok(update): await guard(update); return
    await update.message.reply_text(stats_msg(U(update)))

async def cmd_calendar(update, ctx):
    if not owner_ok(update): await guard(update); return
    n = datetime.now(TZ)
    await update.message.reply_text("📅 التقويم الشهري:", reply_markup=cal_kb(U(update), n.year, n.month))

async def cmd_report(update, ctx):
    if not owner_ok(update): await guard(update); return
    await update.message.reply_text(_report(U(update), "daily"))

async def cmd_add(update, ctx):
    if not owner_ok(update): await guard(update); return
    arg = " ".join(ctx.args).strip() if ctx.args else ""
    if arg:
        parsed = parse_natural(arg)
        if parsed:
            title, due, rec = parsed
            i = add_task(U(update), title, int(due.timestamp()), rec, "task")
            await update.message.reply_text(
                f"تمام ✅ سجلتها!\n📝 {title}\n⏰ {fmt_due(int(due.timestamp()))}\nهنبهك في معادها 👌", reply_markup=MAIN_KB)
            return
        ctx.user_data["new_name"] = arg; ctx.user_data["new_kind"] = "task"; ctx.user_data["awaiting"] = "task_date"
        await update.message.reply_text(f"تمام ✅ «{arg}»\n📅 عايزها امتى؟", reply_markup=date_kb()); return
    ctx.user_data["awaiting"] = "task_name"
    await update.message.reply_text("📝 اكتب اسم المهمة:")

async def cmd_users(update, ctx):
    if not is_admin(update): await guard(update); return
    c = db(); n = c.execute("SELECT COUNT(*) n FROM users").fetchone()["n"]; c.close()
    await update.message.reply_text(f"👥 عدد المستخدمين: {n}")

async def post_init(app):
    try:
        from telegram import BotCommand
        await app.bot.set_my_commands([BotCommand(c, d) for c, d in COMMANDS])
        from telegram import MenuButtonCommands
        await app.bot.set_chat_menu_button(menu_button=MenuButtonCommands())
    except Exception as e:
        log.info("set_my_commands error: %s", e)

def main():
    if not TOKEN:
        log.info("TASKS_BOT_TOKEN not set: tasks bot disabled"); return
    init_db()
    app = Application.builder().token(TOKEN).post_init(post_init).build()
    app.add_handler(CommandHandler("start", start, filters=filters.ChatType.PRIVATE))
    for _n, _f in (("help", cmd_help), ("tasks", cmd_tasks), ("add", cmd_add), ("reminders", cmd_reminders),
                   ("goals", cmd_goals), ("calendar", cmd_calendar), ("stats", cmd_stats), ("report", cmd_report)):
        app.add_handler(CommandHandler(_n, _f))
    app.add_handler(CommandHandler("users", cmd_users))
    app.add_handler(CallbackQueryHandler(on_cb))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND & filters.ChatType.PRIVATE, on_text))
    jq = app.job_queue
    jq.run_repeating(tick, interval=45, first=10)
    jq.run_daily(daily_report, time=dtime(hour=21, tzinfo=TZ))
    jq.run_daily(bedtime, time=dtime(hour=23, minute=30, tzinfo=TZ))
    log.info("tasks bot starting")
    app.run_polling(drop_pending_updates=True)

if __name__ == "__main__":
    main()
