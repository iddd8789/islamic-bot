# -*- coding: utf-8 -*-
import os, html, math, time, asyncio, logging, sqlite3
from datetime import datetime, date, timedelta, time as dtime
from zoneinfo import ZoneInfo

import httpx
from dotenv import load_dotenv
from hijri_converter import Gregorian, Hijri
from telegram import (Update, InlineKeyboardButton as B, InlineKeyboardMarkup as KB,
                      KeyboardButton, ReplyKeyboardMarkup, ReplyKeyboardRemove, BotCommand)
from telegram.error import Forbidden, BadRequest, RetryAfter, TelegramError
from telegram.ext import (Application, CommandHandler, CallbackQueryHandler,
                          MessageHandler, ContextTypes, filters)

from seed import SECTIONS, ITEMS, SURAHS, GOVS, OCCASIONS, DHIKR

load_dotenv()
TOKEN = os.environ["BOT_TOKEN"]
ADMINS = {int(x) for x in os.getenv("ADMIN_IDS", "").replace(" ", "").split(",") if x}
DOSARI_URL = os.getenv("DOSARI_URL", "https://server11.mp3quran.net/yasser/{n:03d}.mp3")
TZ = ZoneInfo("Africa/Cairo")
FMT = "%Y-%m-%d %H:%M:%S"
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("bot")

esc = html.escape
HOME = [B("🏠 القائمة الرئيسية", callback_data="menu")]

# ───────────────────────── قاعدة البيانات ─────────────────────────
db = sqlite3.connect(os.getenv("DB_PATH", "bot.db"), check_same_thread=False)
db.row_factory = sqlite3.Row

def Q(sql, args=()):
    return db.execute(sql, args).fetchall()

def X(sql, args=()):
    cur = db.execute(sql, args); db.commit(); return cur.lastrowid

def now_s():
    return datetime.now(TZ).strftime(FMT)

def init_db():
    db.executescript("""
    CREATE TABLE IF NOT EXISTS users(
      id INTEGER PRIMARY KEY, name TEXT, username TEXT, joined TEXT, last_seen TEXT,
      banned INTEGER DEFAULT 0, bot_blocked INTEGER DEFAULT 0,
      city INTEGER, remind_min INTEGER DEFAULT 0,
      wird_unit TEXT DEFAULT 'pages', wird_target INTEGER DEFAULT 0, wird_day TEXT, wird_done REAL DEFAULT 0, wird_hour INTEGER DEFAULT -1,
      khatma_pages REAL DEFAULT 0, khatma_count INTEGER DEFAULT 0,
      tsb_idx INTEGER DEFAULT 0, tsb_total INTEGER DEFAULT 0,
      daily_hadith INTEGER DEFAULT 0, fast_remind INTEGER DEFAULT 0);
    CREATE TABLE IF NOT EXISTS sections(key TEXT PRIMARY KEY, title TEXT, enabled INTEGER DEFAULT 1,
      kind TEXT, builtin INTEGER DEFAULT 1, pos INTEGER DEFAULT 0);
    CREATE TABLE IF NOT EXISTS items(id INTEGER PRIMARY KEY AUTOINCREMENT, section TEXT, cat TEXT DEFAULT '',
      text TEXT, source TEXT DEFAULT '', repeat INTEGER DEFAULT 1);
    CREATE TABLE IF NOT EXISTS favs(user_id INTEGER, item_id INTEGER, PRIMARY KEY(user_id,item_id));
    CREATE TABLE IF NOT EXISTS tasbih(user_id INTEGER, idx INTEGER, count INTEGER DEFAULT 0, PRIMARY KEY(user_id,idx));
    CREATE TABLE IF NOT EXISTS usage(section TEXT PRIMARY KEY, n INTEGER DEFAULT 0);
    CREATE TABLE IF NOT EXISTS admin_log(id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, admin_id INTEGER, text TEXT);
    CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT);
    CREATE TABLE IF NOT EXISTS scheduled(id INTEGER PRIMARY KEY AUTOINCREMENT, hhmm TEXT, day TEXT, text TEXT,
      daily INTEGER, done INTEGER DEFAULT 0);
    """)
    for i, (k, t, kind) in enumerate(SECTIONS):
        db.execute("INSERT OR IGNORE INTO sections(key,title,kind,builtin,pos) VALUES(?,?,?,1,?)", (k, t, kind, i))
    if not Q("SELECT 1 FROM items LIMIT 1"):
        db.executemany("INSERT INTO items(section,cat,text,source,repeat) VALUES(?,?,?,?,?)", ITEMS)
    db.commit()

def gs(k, d=None):
    r = Q("SELECT value FROM settings WHERE key=?", (k,)); return r[0][0] if r else d

def ss(k, v):
    X("INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (k, v))

def user(uid):
    r = Q("SELECT * FROM users WHERE id=?", (uid,)); return r[0] if r else None

def is_admin(uid): return uid in ADMINS

def alog(uid, text): X("INSERT INTO admin_log(ts,admin_id,text) VALUES(?,?,?)", (now_s(), uid, text))

# ───────────────────────── أدوات عامة ─────────────────────────
async def send(update, context, text, kb=None):
    """يعدّل الرسالة لو جاية من زر، وإلا يبعت رسالة جديدة."""
    cq = update.callback_query
    try:
        if cq:
            await cq.edit_message_text(text, reply_markup=kb, parse_mode="HTML", disable_web_page_preview=True)
        else:
            await update.effective_message.reply_text(text, reply_markup=kb, parse_mode="HTML", disable_web_page_preview=True)
    except BadRequest as e:
        if "not modified" in str(e).lower(): return
        await context.bot.send_message(update.effective_chat.id, text, reply_markup=kb, parse_mode="HTML", disable_web_page_preview=True)

async def safe_send(bot, uid, text=None, copy=None, **kw):
    for _ in range(3):
        try:
            if copy: await bot.copy_message(uid, copy[0], copy[1])
            else: await bot.send_message(uid, text, **kw)
            return True
        except Forbidden:
            X("UPDATE users SET bot_blocked=1 WHERE id=?", (uid,)); return False
        except RetryAfter as e:
            await asyncio.sleep(e.retry_after + 1)
        except TelegramError:
            return False
    return False

_tasks = set()
def bg(coro):
    t = asyncio.create_task(coro); _tasks.add(t); t.add_done_callback(_tasks.discard); return t

async def mass_send(bot, ids, text=None, copy=None, **kw):
    ok = 0
    for uid in ids:
        if await safe_send(bot, uid, text=text, copy=copy, **kw): ok += 1
        await asyncio.sleep(0.05)
    return ok, len(ids) - ok

def bar(frac, n=10):
    k = max(0, min(n, int(round(frac * n)))); return "▓" * k + "░" * (n - k)

def grid(btns, n=2): return [btns[i:i + n] for i in range(0, len(btns), n)]

# ───────────────────────── التاريخ الهجري ─────────────────────────
HM = ["محرم","صفر","ربيع الأول","ربيع الآخر","جمادى الأولى","جمادى الآخرة","رجب","شعبان","رمضان","شوال","ذو القعدة","ذو الحجة"]
WD = ["الاثنين","الثلاثاء","الأربعاء","الخميس","الجمعة","السبت","الأحد"]

def hijri_of(d): return Gregorian(d.year, d.month, d.day).to_hijri()
def hstr(d):
    h = hijri_of(d); return f"{h.day} {HM[h.month-1]} {h.year} هـ"

def upcoming(today, n=5):
    hy = hijri_of(today).year; res = []
    for y in (hy, hy + 1):
        for m, d, name in OCCASIONS:
            try: dt = Hijri(y, m, d).to_date()
            except Exception: continue
            if dt >= today: res.append((dt, name, m, d, y))
    res.sort(); return res[:n]

def fasting_reasons(d):
    h = hijri_of(d)
    if h.month == 9: return []
    if (h.month == 10 and h.day == 1) or (h.month == 12 and h.day in (10, 11, 12, 13)): return []
    r = []
    if d.weekday() == 0: r.append("يوم الاثنين")
    if d.weekday() == 3: r.append("يوم الخميس")
    if h.day in (13, 14, 15): r.append("الأيام البيض (13-14-15)")
    if h.month == 1 and h.day in (9, 10): r.append("تاسوعاء وعاشوراء")
    if h.month == 12 and h.day == 9: r.append("يوم عرفة (لغير الحاج)")
    if h.month == 12 and h.day <= 9: r.append("من أيام العشر من ذي الحجة")
    if h.month == 10 and h.day == 2: r.append("ابدأ صيام ستة أيام من شوال")
    return r

# ───────────────────────── الدخول والاشتراك ─────────────────────────
async def is_member(bot, ch, uid):
    try:
        m = await bot.get_chat_member(ch, uid)
        return m.status in ("member", "administrator", "creator", "restricted")
    except TelegramError as e:
        log.warning("subscription check failed: %s", e); return True  # لو البوت مش أدمن في القناة نسمح بالدخول

async def gate(update, context):
    u = update.effective_user
    if not u: return False
    row = user(u.id)
    if not row:
        X("INSERT INTO users(id,name,username,joined,last_seen) VALUES(?,?,?,?,?)",
          (u.id, u.full_name, u.username, now_s(), now_s()))
    else:
        X("UPDATE users SET name=?,username=?,last_seen=?,bot_blocked=0 WHERE id=?", (u.full_name, u.username, now_s(), u.id))
    if row and row["banned"] and not is_admin(u.id):
        await send(update, context, "🚫 تم حظرك من استخدام البوت."); return False
    ch = gs("channel")
    if ch and gs("force_sub") == "1" and not is_admin(u.id):
        if not await is_member(context.bot, ch, u.id):
            kb = KB([[B("📢 اشترك في القناة", url=f"https://t.me/{ch.lstrip('@')}")],
                     [B("✅ اشتركت، تحقّق", callback_data="menu")]])
            await send(update, context, "للاستمرار في استخدام البوت اشترك في القناة أولاً 👇", kb); return False
    return True

# ───────────────────────── القائمة الرئيسية ─────────────────────────
def main_kb(uid):
    secs = Q("SELECT key,title FROM sections WHERE enabled=1 ORDER BY pos,rowid")
    rows = grid([B(s["title"], callback_data=f"s:{s['key']}") for s in secs], 2)
    ch = gs("channel")
    if ch and gs("force_sub") != "1":
        rows.append([B("📢 قناتنا (اشتراك اختياري)", url=f"https://t.me/{ch.lstrip('@')}")])
    if is_admin(uid): rows.append([B("🛠 لوحة التحكم", callback_data="a:home")])
    return KB(rows)

async def show_menu(update, context):
    uid = update.effective_user.id
    await send(update, context, "🌙 <b>السلام عليكم ورحمة الله</b>\nاختر القسم الذي تريده:", main_kb(uid))

async def open_section(update, context, key):
    uid = update.effective_user.id
    r = Q("SELECT * FROM sections WHERE key=?", (key,))
    if not r: return await send(update, context, "القسم غير موجود.", KB([HOME]))
    s = r[0]
    if not s["enabled"] and not is_admin(uid):
        return await send(update, context, "هذا القسم متوقف مؤقتاً.", KB([HOME]))
    X("INSERT INTO usage(section,n) VALUES(?,1) ON CONFLICT(section) DO UPDATE SET n=n+1", (key,))
    fn = SPECIAL.get(key) if s["kind"] == "special" else None
    if fn: return await fn(update, context)
    if key == "hadith":
        n = len(items_for(key, -1))
        return await show_item(update, context, key, -1, date.today().toordinal() % n if n else 0)
    cats = cats_of(key)
    if cats:
        rows = grid([B(c["cat"], callback_data=f"c:{key}:{i}") for i, c in enumerate(cats)], 2)
        rows.append(HOME)
        return await send(update, context, f"<b>{esc(s['title'])}</b>\nاختر التصنيف:", KB(rows))
    await show_item(update, context, key, -1, 0)

# ───────────────────────── المحتوى (أذكار/آيات/أدعية/أحاديث) ─────────────────────────
def cats_of(key):
    return Q("SELECT cat, MIN(id) m FROM items WHERE section=? AND cat!='' GROUP BY cat ORDER BY m", (key,))

def items_for(key, ci):
    if ci >= 0:
        cats = cats_of(key)
        if ci < len(cats):
            return Q("SELECT * FROM items WHERE section=? AND cat=? ORDER BY id", (key, cats[ci]["cat"]))
    return Q("SELECT * FROM items WHERE section=? ORDER BY id", (key,))

async def show_item(update, context, key, ci, pos):
    uid = update.effective_user.id
    sec = Q("SELECT title FROM sections WHERE key=?", (key,))
    title = sec[0]["title"] if sec else ""
    its = items_for(key, ci)
    back = B("🔙 رجوع", callback_data=f"s:{key}" if ci >= 0 else "menu")
    if not its:
        return await send(update, context, "لا يوجد محتوى في هذا القسم بعد.", KB([[back]]))
    pos %= len(its); it = its[pos]
    cat = f"\n<i>{esc(it['cat'])}</i>" if it["cat"] else ""
    txt = f"<b>{esc(title)}</b> ({pos+1}/{len(its)}){cat}\n\n{esc(it['text'])}"
    if it["source"]: txt += f"\n\n📚 <i>{esc(it['source'])}</i>"
    if it["repeat"] and it["repeat"] > 1: txt += f"\n🔁 التكرار: <b>{it['repeat']}</b>"
    isfav = bool(Q("SELECT 1 FROM favs WHERE user_id=? AND item_id=?", (uid, it["id"])))
    kb = KB([[B("▶️ التالي", callback_data=f"i:{key}:{ci}:{pos+1}"), B("◀️ السابق", callback_data=f"i:{key}:{ci}:{pos-1}")],
             [B("💔 إزالة من المفضلة" if isfav else "⭐ أضف للمفضلة", callback_data=f"fav:{it['id']}:{key}:{ci}:{pos}")],
             [back, HOME[0]]])
    await send(update, context, txt, kb)

async def sp_favs(update, context, pos=0):
    uid = update.effective_user.id
    its = Q("SELECT i.* FROM favs f JOIN items i ON i.id=f.item_id WHERE f.user_id=? ORDER BY f.rowid", (uid,))
    if not its:
        return await send(update, context, "⭐ لا توجد عناصر في المفضلة بعد.\nاضغط «أضف للمفضلة» أسفل أي ذكر أو دعاء.", KB([HOME]))
    pos %= len(its); it = its[pos]
    txt = f"⭐ <b>المفضلة</b> ({pos+1}/{len(its)})\n\n{esc(it['text'])}"
    if it["source"]: txt += f"\n\n📚 <i>{esc(it['source'])}</i>"
    if it["repeat"] and it["repeat"] > 1: txt += f"\n🔁 التكرار: <b>{it['repeat']}</b>"
    kb = KB([[B("▶️ التالي", callback_data=f"fv:{pos+1}"), B("◀️ السابق", callback_data=f"fv:{pos-1}")],
             [B("💔 إزالة", callback_data=f"fvr:{it['id']}:{pos}")], HOME])
    await send(update, context, txt, kb)

# ───────────────────────── السور (ياسر الدوسري) ─────────────────────────
async def sp_surahs(update, context, page=0):
    per = 20; pages = math.ceil(114 / per); page %= pages
    btns = [B(f"{n}. {SURAHS[n-1]}", callback_data=f"su:{n}") for n in range(page * per + 1, min(114, (page + 1) * per) + 1)]
    rows = grid(btns, 2)
    rows.append([B("▶️", callback_data=f"ps:{page+1}"), B(f"{page+1}/{pages}", callback_data="noop"), B("◀️", callback_data=f"ps:{page-1}")])
    rows.append(HOME)
    await send(update, context, "🎧 <b>القرآن الكريم بصوت الشيخ ياسر الدوسري</b>\nاختر السورة:", KB(rows))

async def play_surah(update, context, n):
    url = DOSARI_URL.format(n=n); name = SURAHS[n - 1]
    cap = f"سورة {name} — بصوت الشيخ ياسر الدوسري"
    try:
        await context.bot.send_audio(update.effective_chat.id, audio=url, caption=cap, title=f"سورة {name}", performer="ياسر الدوسري")
    except TelegramError:
        await context.bot.send_message(update.effective_chat.id, f"🎧 {cap}\n(الملف كبير على تيليجرام، استمع من الرابط)",
                                       reply_markup=KB([[B("▶️ استمع", url=url)]]))

# ───────────────────────── السبحة ─────────────────────────
async def sp_tasbih(update, context):
    uid = update.effective_user.id; u = user(uid); idx = u["tsb_idx"] % len(DHIKR)
    r = Q("SELECT count FROM tasbih WHERE user_id=? AND idx=?", (uid, idx)); cnt = r[0][0] if r else 0
    txt = f"📿 <b>السبحة الإلكترونية</b>\n\n<b>{esc(DHIKR[idx])}</b>\n\nالعدد: <b>{cnt}</b>\nإجمالي تسبيحك: {u['tsb_total']}"
    kb = KB([[B(f"📿 سَبِّح ({cnt})", callback_data="tp")],
             [B("🔄 تصفير العداد", callback_data="tr"), B("🔀 تغيير الذكر", callback_data="td")], HOME])
    await send(update, context, txt, kb)

# ───────────────────────── الورد والختمة ─────────────────────────
KH_PAGES, KH_AYAT = 604, 6236

def add_khatma(uid, pages):
    u = user(uid); p = u["khatma_pages"] + pages; c = u["khatma_count"]; done = False
    while p >= KH_PAGES: p -= KH_PAGES; c += 1; done = True
    X("UPDATE users SET khatma_pages=?,khatma_count=? WHERE id=?", (p, c, uid)); return done

def wird_state(uid):
    u = user(uid); today = str(date.today())
    if u["wird_day"] != today:
        X("UPDATE users SET wird_day=?,wird_done=0 WHERE id=?", (today, uid)); u = user(uid)
    return u

async def sp_wird(update, context, setup=False):
    uid = update.effective_user.id; u = wird_state(uid)
    if setup or not u["wird_target"]:
        kb = KB([[B("📄 بالصفحات", callback_data="wdu:pages"), B("🔢 بالآيات", callback_data="wdu:ayat")], HOME])
        return await send(update, context, "📅 <b>الورد اليومي</b>\nبماذا تريد تحديد وردك؟", kb)
    pages = u["wird_unit"] == "pages"; unit = "صفحة" if pages else "آية"
    t, d = u["wird_target"], u["wird_done"]
    txt = (f"📅 <b>وردك اليومي</b>\n\nالهدف: <b>{t}</b> {unit}\nالمنجز اليوم: <b>{d:g}</b>\n{bar(d/t)} {min(100,int(d/t*100))}%")
    if d >= t: txt += "\n\n🎉 ما شاء الله، أتممت وردك اليوم!"
    hr = u["wird_hour"]; txt += f"\n⏰ التذكير: {'الساعة %02d:00' % hr if hr >= 0 else 'متوقف'}"
    adds = (1, 2, 5) if pages else (5, 10, 20)
    kb = KB([[B(f"✅ قرأت +{a}", callback_data=f"wdadd:{a}") for a in adds],
             [B("⚙️ تغيير الهدف", callback_data="wdset"), B("⏰ ضبط التذكير", callback_data="wdhs")], HOME])
    await send(update, context, txt, kb)

async def sp_khatma(update, context):
    u = user(update.effective_user.id); p = u["khatma_pages"]
    txt = (f"📗 <b>ختمة القرآن</b>\n\n{bar(p/KH_PAGES, 12)} {p/KH_PAGES*100:.1f}%\n"
           f"الصفحة: <b>{int(p)}</b> من {KH_PAGES}\nالجزء التقريبي: {int(p // 20.14) + 1} من 30\n"
           f"عدد الختمات المكتملة: <b>{u['khatma_count']}</b>\n\n<i>الصفحات التي تسجلها في «الورد اليومي» تُضاف هنا تلقائياً.</i>")
    kb = KB([[B(f"+{n} صفحة", callback_data=f"khadd:{n}") for n in (1, 5, 10)],
             [B("🔁 بدء ختمة جديدة", callback_data="khreset")], HOME])
    await send(update, context, txt, kb)

# ───────────────────────── مواقيت الصلاة ─────────────────────────
PR5 = [("Fajr", "الفجر"), ("Dhuhr", "الظهر"), ("Asr", "العصر"), ("Maghrib", "المغرب"), ("Isha", "العشاء")]
PR_ALL = [PR5[0], ("Sunrise", "الشروق")] + PR5[1:]
_tcache = {}

async def timings(ci, d):
    k = (ci, d)
    if k in _tcache: return _tcache[k]
    for kk in [x for x in _tcache if x[1] < date.today()]: _tcache.pop(kk, None)
    _, lat, lng = GOVS[ci]
    async with httpx.AsyncClient(timeout=15) as c:
        r = await c.get(f"https://api.aladhan.com/v1/timings/{d.strftime('%d-%m-%Y')}",
                        params={"latitude": lat, "longitude": lng, "method": 5, "timezonestring": "Africa/Cairo"})
    r.raise_for_status()
    t = {k: v.split()[0] for k, v in r.json()["data"]["timings"].items()}
    _tcache[k] = t; return t

def f12(t):
    h, m = map(int, t[:5].split(":")); return f"{(h % 12) or 12}:{m:02d} {'ص' if h < 12 else 'م'}"

def city_kb():
    rows = grid([B(g[0], callback_data=f"prc:{i}") for i, g in enumerate(GOVS)], 3); rows.append(HOME); return KB(rows)

async def sp_prayer(update, context):
    uid = update.effective_user.id; u = user(uid)
    if u["city"] is None:
        return await send(update, context, "🕌 اختر محافظتك لعرض مواقيت الصلاة:", city_kb())
    ci = u["city"]; today = datetime.now(TZ).date(); now = datetime.now(TZ)
    try:
        t = await timings(ci, today)
    except Exception as e:
        log.warning("timings: %s", e)
        return await send(update, context, "تعذّر جلب المواقيت الآن، حاول بعد قليل.", KB([HOME]))
    lines = [f"🕌 <b>مواقيت الصلاة — {GOVS[ci][0]}</b>",
             f"📅 {WD[today.weekday()]} {today.strftime('%d-%m-%Y')} | {hstr(today)}", ""]
    for k, n in PR_ALL: lines.append(f"{'🌅' if k=='Sunrise' else '🔹'} {n}: <b>{f12(t[k])}</b>")
    nxt = None
    for k, n in PR5:
        h, m = map(int, t[k][:5].split(":")); dt = datetime.combine(today, dtime(h, m), TZ)
        if dt > now: nxt = (n, dt); break
    if not nxt:
        try:
            t2 = await timings(ci, today + timedelta(days=1)); h, m = map(int, t2["Fajr"][:5].split(":"))
            nxt = ("الفجر", datetime.combine(today + timedelta(days=1), dtime(h, m), TZ))
        except Exception: pass
    if nxt:
        mins = int((nxt[1] - now).total_seconds() // 60)
        lines += ["", f"⏳ الصلاة القادمة: <b>{nxt[0]}</b> بعد {mins//60} ساعة و{mins%60} دقيقة"]
    rm = u["remind_min"]
    lines += ["", f"🔔 التذكير قبل الأذان: <b>{str(rm)+' دقيقة' if rm else 'متوقف'}</b>"]
    opts = [("🔕 إيقاف", 0)] + [(f"{m}د", m) for m in (5, 10, 15, 20, 30)]
    kb = KB([[B(("✅ " if rm == v else "") + l, callback_data=f"prr:{v}") for l, v in opts],
             [B("📍 تغيير المحافظة", callback_data="prcl"), B("🗓 التاريخ الهجري", callback_data="s:hijri")], HOME])
    await send(update, context, "\n".join(lines), kb)

# ───────────────────────── الهجري والمناسبات / الصيام ─────────────────────────
async def sp_hijri(update, context):
    today = datetime.now(TZ).date()
    lines = ["🗓 <b>التاريخ الهجري</b>", f"اليوم: {WD[today.weekday()]} <b>{hstr(today)}</b>",
             f"الموافق: {today.strftime('%d-%m-%Y')}", "", "✨ <b>المناسبات القادمة</b>"]
    for dt, name, m, d, y in upcoming(today, 5):
        left = (dt - today).days
        lines.append(f"• {esc(name)} — {d} {HM[m-1]} {y} هـ ({dt.strftime('%d-%m-%Y')}) — "
                     f"{'اليوم 🎉' if left == 0 else f'بعد {left} يوم'}")
    lines += ["", "<i>ملاحظة: قد يختلف التاريخ يوماً واحداً حسب رؤية الهلال وإعلان دار الإفتاء.</i>"]
    await send(update, context, "\n".join(lines), KB([HOME]))

async def sp_fasting(update, context):
    uid = update.effective_user.id; u = user(uid); today = datetime.now(TZ).date()
    lines = ["🌙 <b>صيام الأيام المستحبة</b>", "", "<b>الأيام القادمة (14 يوماً):</b>"]
    found = 0
    for i in range(0, 14):
        d = today + timedelta(days=i); r = fasting_reasons(d)
        if r:
            found += 1; lines.append(f"• {WD[d.weekday()]} {d.strftime('%d-%m')} ({hstr(d)}) — {'، '.join(r)}")
    if not found: lines.append("لا توجد أيام مستحبة قريبة.")
    on = u["fast_remind"]
    lines += ["", f"🔔 التذكير مساء اليوم السابق: <b>{'مفعّل' if on else 'متوقف'}</b>"]
    kb = KB([[B("🔕 إيقاف التذكير" if on else "🔔 تفعيل التذكير", callback_data="tg:fast_remind:fasting")], HOME])
    await send(update, context, "\n".join(lines), kb)

# ───────────────────────── القبلة ─────────────────────────
KAABA = (21.4225, 39.8262)
DIRS = ["شمال", "شمال شرق", "شرق", "جنوب شرق", "جنوب", "جنوب غرب", "غرب", "شمال غرب"]
ARROWS = ["⬆️", "↗️", "➡️", "↘️", "⬇️", "↙️", "⬅️", "↖️"]

def qibla(lat, lng):
    p1, p2, dl = math.radians(lat), math.radians(KAABA[0]), math.radians(KAABA[1] - lng)
    br = (math.degrees(math.atan2(math.sin(dl) * math.cos(p2),
          math.cos(p1) * math.sin(p2) - math.sin(p1) * math.cos(p2) * math.cos(dl))) + 360) % 360
    a = math.sin((p2 - p1) / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return br, 6371 * 2 * math.asin(math.sqrt(a))

def qibla_text(lat, lng, where):
    br, km = qibla(lat, lng); i = int((br + 22.5) // 45) % 8
    return (f"🧭 <b>اتجاه القبلة — {esc(where)}</b>\n\n{ARROWS[i]} الزاوية: <b>{br:.1f}°</b> من الشمال باتجاه عقارب الساعة\n"
            f"الاتجاه التقريبي: <b>{DIRS[i]}</b>\nالمسافة إلى الكعبة: {km:,.0f} كم\n\n"
            "افتح تطبيق البوصلة في هاتفك ووجّه نفسك إلى هذه الزاوية.")

QIBLA_LINK = [B("🌍 بوصلة القبلة (Google)", url="https://qiblafinder.withgoogle.com/")]

async def sp_qibla(update, context):
    u = user(update.effective_user.id); rows = []
    if u["city"] is not None: rows.append([B(f"📍 حسب محافظتي ({GOVS[u['city']][0]})", callback_data="qbc")])
    rows += [[B("اختيار محافظة", callback_data="qbl")], QIBLA_LINK, HOME]
    await send(update, context, "🧭 <b>القبلة والبوصلة</b>\nاختر محافظتك، أو أرسل موقعك الحالي من الزر أسفل الشاشة لنتيجة أدق.", KB(rows))
    await context.bot.send_message(update.effective_chat.id, "👇 أرسل موقعك للحصول على اتجاه القبلة بدقة",
        reply_markup=ReplyKeyboardMarkup([[KeyboardButton("📍 إرسال موقعي", request_location=True)]], resize_keyboard=True, one_time_keyboard=True))

async def on_location(update, context):
    if not await gate(update, context): return
    loc = update.effective_message.location
    await update.effective_message.reply_text("تم استلام موقعك ✅", reply_markup=ReplyKeyboardRemove())
    await update.effective_message.reply_text(qibla_text(loc.latitude, loc.longitude, "موقعك"), parse_mode="HTML", reply_markup=KB([QIBLA_LINK, HOME]))

# ───────────────────────── الإعدادات / المفضلة ─────────────────────────
TOGGLES = {"daily_hadith": "📜 حديث اليوم كل صباح (8 ص)", "fast_remind": "🌙 تذكير الصيام المستحب"}

async def sp_settings(update, context, back="s:settings"):
    u = user(update.effective_user.id)
    rows = [[B(("✅ " if u[k] else "▫️ ") + l, callback_data=f"tg:{k}:settings")] for k, l in TOGGLES.items()]
    rows.append([B("🕌 تغيير المحافظة", callback_data="prcl")]); rows.append(HOME)
    await send(update, context, "⚙️ <b>الإعدادات</b>\nاضغط لتشغيل/إيقاف الخدمة:", KB(rows))

SPECIAL = {"surahs": sp_surahs, "prayer": sp_prayer, "qibla": sp_qibla, "tasbih": sp_tasbih, "wird": sp_wird,
           "khatma": sp_khatma, "hijri": sp_hijri, "fasting": sp_fasting, "favorites": sp_favs, "settings": sp_settings}

# ───────────────────────── موزّع الأزرار ─────────────────────────
async def cb(update, context):
    q = update.callback_query; await q.answer()
    if not await gate(update, context): return
    p = q.data.split(":"); c = p[0]; uid = q.from_user.id
    if c == "noop": return
    if c == "menu": return await show_menu(update, context)
    if c == "a":
        if not is_admin(uid): return
        return await admin_cb(update, context, p[1:])
    if c == "s": return await open_section(update, context, p[1])
    if c == "c": return await show_item(update, context, p[1], int(p[2]), 0)
    if c == "i": return await show_item(update, context, p[1], int(p[2]), int(p[3]))
    if c == "fav":
        iid = int(p[1])
        if Q("SELECT 1 FROM favs WHERE user_id=? AND item_id=?", (uid, iid)): X("DELETE FROM favs WHERE user_id=? AND item_id=?", (uid, iid))
        else: X("INSERT OR IGNORE INTO favs VALUES(?,?)", (uid, iid))
        return await show_item(update, context, p[2], int(p[3]), int(p[4]))
    if c == "fv": return await sp_favs(update, context, int(p[1]))
    if c == "fvr":
        X("DELETE FROM favs WHERE user_id=? AND item_id=?", (uid, int(p[1]))); return await sp_favs(update, context, int(p[2]))
    if c == "ps": return await sp_surahs(update, context, int(p[1]))
    if c == "su": return await play_surah(update, context, int(p[1]))
    # السبحة
    if c == "tp":
        idx = user(uid)["tsb_idx"]
        X("INSERT INTO tasbih VALUES(?,?,1) ON CONFLICT(user_id,idx) DO UPDATE SET count=count+1", (uid, idx))
        X("UPDATE users SET tsb_total=tsb_total+1 WHERE id=?", (uid,)); return await sp_tasbih(update, context)
    if c == "tr":
        X("UPDATE tasbih SET count=0 WHERE user_id=? AND idx=?", (uid, user(uid)["tsb_idx"])); return await sp_tasbih(update, context)
    if c == "td":
        rows = grid([B(d, callback_data=f"tds:{i}") for i, d in enumerate(DHIKR)], 2); rows.append(HOME)
        return await send(update, context, "اختر الذكر:", KB(rows))
    if c == "tds":
        X("UPDATE users SET tsb_idx=? WHERE id=?", (int(p[1]), uid)); return await sp_tasbih(update, context)
    # الورد
    if c == "wdset": return await sp_wird(update, context, setup=True)
    if c == "wdu":
        X("UPDATE users SET wird_unit=? WHERE id=?", (p[1], uid))
        opts = (1, 2, 5, 10, 20) if p[1] == "pages" else (10, 20, 50, 100)
        rows = [[B(f"{n} {'صفحة' if p[1]=='pages' else 'آية'}", callback_data=f"wdt:{n}") for n in opts], HOME]
        return await send(update, context, "كم تريد أن تقرأ يومياً؟", KB(rows))
    if c == "wdt":
        X("UPDATE users SET wird_target=?,wird_done=0,wird_day=? WHERE id=?", (int(p[1]), str(date.today()), uid)); return await sp_wird(update, context)
    if c == "wdadd":
        u = wird_state(uid); n = int(p[1]); X("UPDATE users SET wird_done=wird_done+? WHERE id=?", (n, uid))
        pages = n if u["wird_unit"] == "pages" else n * KH_PAGES / KH_AYAT
        if add_khatma(uid, pages): await context.bot.send_message(uid, "🎉 ما شاء الله! أتممت ختمة كاملة، تقبّل الله منك.")
        return await sp_wird(update, context)
    if c == "wdhs":
        hrs = (4, 6, 8, 12, 16, 18, 20, 22)
        rows = grid([B(f"{h:02d}:00", callback_data=f"wdh:{h}") for h in hrs], 4) + [[B("🔕 إيقاف", callback_data="wdh:-1")], HOME]
        return await send(update, context, "اختر وقت تذكير الورد اليومي:", KB(rows))
    if c == "wdh":
        X("UPDATE users SET wird_hour=? WHERE id=?", (int(p[1]), uid)); return await sp_wird(update, context)
    # الختمة
    if c == "khadd":
        if add_khatma(uid, int(p[1])): await context.bot.send_message(uid, "🎉 ما شاء الله! أتممت ختمة كاملة، تقبّل الله منك.")
        return await sp_khatma(update, context)
    if c == "khreset":
        X("UPDATE users SET khatma_pages=0 WHERE id=?", (uid,)); return await sp_khatma(update, context)
    # الصلاة
    if c == "prcl": return await send(update, context, "🕌 اختر محافظتك:", city_kb())
    if c == "prc":
        X("UPDATE users SET city=? WHERE id=?", (int(p[1]), uid)); return await sp_prayer(update, context)
    if c == "prr":
        X("UPDATE users SET remind_min=? WHERE id=?", (int(p[1]), uid)); return await sp_prayer(update, context)
    # القبلة
    if c == "qbl":
        rows = grid([B(g[0], callback_data=f"qbg:{i}") for i, g in enumerate(GOVS)], 3); rows.append(HOME)
        return await send(update, context, "اختر محافظتك:", KB(rows))
    if c in ("qbc", "qbg"):
        ci = user(uid)["city"] if c == "qbc" else int(p[1])
        if ci is None: return
        n, la, lo = GOVS[ci]; return await send(update, context, qibla_text(la, lo, n), KB([QIBLA_LINK, HOME]))
    # تبديل إعداد
    if c == "tg":
        if p[1] in TOGGLES or p[1] == "fast_remind":
            X(f"UPDATE users SET {p[1]}=1-{p[1]} WHERE id=?", (uid,))
        return await open_section(update, context, p[2]) if len(p) > 2 else None

# ───────────────────────── لوحة التحكم ─────────────────────────
AUD = {"all": "الجميع", "active": "النشطون (آخر 7 أيام)", "inactive": "غير النشطين (+7 أيام)",
       "new": "المنضمون حديثاً (7 أيام)", "city": "من حدّد محافظته", "wird": "من فعّل الورد اليومي"}

def audience(kind):
    cut = (datetime.now(TZ) - timedelta(days=7)).strftime(FMT)
    base = "banned=0 AND bot_blocked=0"
    w = {"all": "", "active": f" AND last_seen>='{cut}'", "inactive": f" AND last_seen<'{cut}'",
         "new": f" AND joined>='{cut}'", "city": " AND city IS NOT NULL", "wird": " AND wird_target>0"}[kind]
    return [r[0] for r in Q(f"SELECT id FROM users WHERE {base}{w}")]

ABACK = [B("🔙 لوحة التحكم", callback_data="a:home")]

def admin_kb():
    return KB([[B("📊 الإحصائيات", callback_data="a:st"), B("📜 سجل العمليات", callback_data="a:lg")],
               [B("📢 رسالة جماعية", callback_data="a:bc"), B("📨 إشعار لمستخدم", callback_data="a:nt")],
               [B("🚫 حظر مستخدم", callback_data="a:ban"), B("✅ فك حظر", callback_data="a:unban")],
               [B("🧩 الأقسام والمحتوى", callback_data="a:sc"), B("⏰ الرسائل المجدولة", callback_data="a:sm")],
               [B("📣 اشتراك القناة", callback_data="a:fs")], HOME])

def prev(t, n=30): t = (t or "").replace("\n", " "); return t[:n] + ("…" if len(t) > n else "")

async def admin_cb(update, context, p):
    uid = update.effective_user.id; a = p[0]; ud = context.user_data
    if a == "home":
        ud.pop("flow", None); return await send(update, context, "🛠 <b>لوحة التحكم</b>", admin_kb())
    if a == "st":
        cut7 = (datetime.now(TZ) - timedelta(days=7)).strftime(FMT); today = datetime.now(TZ).strftime("%Y-%m-%d")
        def c(w, args=()): return Q("SELECT COUNT(*) FROM users WHERE " + w, args)[0][0]
        top = Q("SELECT s.title,u.n FROM usage u JOIN sections s ON s.key=u.section ORDER BY u.n DESC LIMIT 5")
        total_tsb = Q("SELECT COALESCE(SUM(tsb_total),0) FROM users")[0][0]
        txt = ("📊 <b>الإحصائيات</b>\n\n"
               "👥 إجمالي المستخدمين: <b>%d</b>\n🟢 نشطون اليوم: %d\n📆 نشطون آخر 7 أيام: %d\n🆕 انضموا اليوم: %d\n"
               "🚫 محظورون: %d\n⛔ أوقفوا البوت: %d\n🕌 حدّدوا محافظة: %d\n📿 إجمالي التسبيح: %d\n\n🔥 <b>أكثر الأقسام استخداماً</b>\n"
               % (c("1=1"), c("last_seen>=?", (today,)), c("last_seen>=?", (cut7,)), c("joined>=?", (today,)),
                  c("banned=1"), c("bot_blocked=1"), c("city IS NOT NULL"), total_tsb))
        txt += "\n".join(f"{i+1}. {esc(r[0])} — {r[1]}" for i, r in enumerate(top)) or "لا توجد بيانات بعد."
        return await send(update, context, txt, KB([ABACK]))
    if a == "lg":
        rows = Q("SELECT * FROM admin_log ORDER BY id DESC LIMIT 20")
        txt = "📜 <b>آخر العمليات</b>\n\n" + ("\n".join(f"• {r['ts'][5:16]} — {esc(r['text'])}" for r in rows) or "لا يوجد سجل.")
        return await send(update, context, txt, KB([ABACK]))
    if a == "bc":
        rows = grid([B(l, callback_data=f"a:bca:{k}") for k, l in AUD.items()], 2) + [ABACK]
        return await send(update, context, "📢 اختر الفئة المستهدفة:", KB(rows))
    if a == "bca":
        ud["flow"] = {"name": "bc", "step": "msg", "aud": p[1]}
        return await send(update, context, f"الفئة: <b>{AUD[p[1]]}</b> ({len(audience(p[1]))} مستخدم)\nأرسل الآن الرسالة (نص/صورة/ملف…) أو /cancel", KB([ABACK]))
    if a == "bcgo":
        f = ud.pop("flow", None)
        if not f or f.get("step") != "confirm": return
        ids = audience(f["aud"]); src = f["src"]; bot = context.bot
        await send(update, context, f"⏳ جاري الإرسال إلى {len(ids)} مستخدم…", KB([ABACK]))
        async def job():
            ok, bad = await mass_send(bot, ids, copy=src)
            alog(uid, f"إذاعة ({AUD[f['aud']]}): نجح {ok} / فشل {bad}")
            await safe_send(bot, uid, f"✅ انتهت الإذاعة: وصلت إلى {ok}، وفشلت مع {bad}.")
        bg(job()); return
    if a == "nt":
        ud["flow"] = {"name": "notify", "step": "id"}
        return await send(update, context, "أرسل ID المستخدم (رقم):", KB([ABACK]))
    if a in ("ban", "unban"):
        ud["flow"] = {"name": a, "step": "id"}
        return await send(update, context, "أرسل ID المستخدم:", KB([ABACK]))
    # الأقسام والمحتوى
    if a == "sc":
        secs = Q("SELECT key,title,enabled FROM sections ORDER BY pos,rowid")
        rows = [[B(("✅ " if s["enabled"] else "⛔ ") + s["title"], callback_data=f"a:se:{s['key']}")] for s in secs]
        rows += [[B("➕ إضافة قسم جديد", callback_data="a:sadd")], ABACK]
        return await send(update, context, "🧩 <b>الأقسام</b> — اختر قسماً للتحكم فيه:", KB(rows))
    if a == "sadd":
        ud["flow"] = {"name": "sadd", "step": "title"}
        return await send(update, context, "أرسل اسم القسم الجديد (يمكن إضافة إيموجي في أوله):", KB([ABACK]))
    if a == "se":
        s = Q("SELECT * FROM sections WHERE key=?", (p[1],))[0]
        rows = [[B("⛔ إيقاف القسم" if s["enabled"] else "✅ تشغيل القسم", callback_data=f"a:tg:{s['key']}"),
                 B("✏️ تغيير الاسم", callback_data=f"a:rn:{s['key']}")]]
        if s["kind"] == "content": rows.append([B("📚 إدارة المحتوى", callback_data=f"a:cs:{s['key']}:0")])
        if not s["builtin"]: rows.append([B("🗑 حذف القسم", callback_data=f"a:sd:{s['key']}")])
        rows.append([B("🔙 الأقسام", callback_data="a:sc")])
        return await send(update, context, f"<b>{esc(s['title'])}</b>\nالحالة: {'يعمل ✅' if s['enabled'] else 'متوقف ⛔'}", KB(rows))
    if a == "tg":
        X("UPDATE sections SET enabled=1-enabled WHERE key=?", (p[1],)); alog(uid, f"تبديل حالة القسم {p[1]}")
        return await admin_cb(update, context, ["se", p[1]])
    if a == "rn":
        ud["flow"] = {"name": "srn", "step": "title", "key": p[1]}
        return await send(update, context, "أرسل الاسم الجديد:", KB([ABACK]))
    if a == "sd":
        s = Q("SELECT * FROM sections WHERE key=? AND builtin=0", (p[1],))
        if s:
            X("DELETE FROM items WHERE section=?", (p[1],)); X("DELETE FROM sections WHERE key=?", (p[1],)); alog(uid, f"حذف القسم {s[0]['title']}")
        return await admin_cb(update, context, ["sc"])
    if a == "cs":
        key, page = p[1], int(p[2]); its = Q("SELECT * FROM items WHERE section=? ORDER BY id", (key,)); per = 8
        pages = max(1, math.ceil(len(its) / per)); page %= pages
        rows = [[B(f"#{i['id']} {('['+i['cat']+'] ') if i['cat'] else ''}{prev(i['text'], 25)}", callback_data=f"a:ci:{i['id']}")] for i in its[page*per:(page+1)*per]]
        rows.append([B("▶️", callback_data=f"a:cs:{key}:{page+1}"), B(f"{page+1}/{pages}", callback_data="noop"), B("◀️", callback_data=f"a:cs:{key}:{page-1}")])
        rows += [[B("➕ إضافة عنصر", callback_data=f"a:add:{key}")], [B("🔙 القسم", callback_data=f"a:se:{key}")]]
        return await send(update, context, f"📚 عدد العناصر: {len(its)}", KB(rows))
    if a == "ci":
        r = Q("SELECT * FROM items WHERE id=?", (int(p[1]),))
        if not r: return await admin_cb(update, context, ["sc"])
        i = r[0]
        txt = (f"<b>#{i['id']}</b>\n\n{esc(i['text'])}\n\n📚 المصدر: {esc(i['source'] or '-')}\n🔁 التكرار: {i['repeat']}\n🏷 التصنيف: {esc(i['cat'] or '-')}")
        rows = [[B("✏️ النص", callback_data=f"a:ed:{i['id']}:text"), B("✏️ المصدر", callback_data=f"a:ed:{i['id']}:source")],
                [B("✏️ التكرار", callback_data=f"a:ed:{i['id']}:repeat"), B("✏️ التصنيف", callback_data=f"a:ed:{i['id']}:cat")],
                [B("🗑 حذف", callback_data=f"a:del:{i['id']}")], [B("🔙 القائمة", callback_data=f"a:cs:{i['section']}:0")]]
        return await send(update, context, txt, KB(rows))
    if a == "ed":
        ud["flow"] = {"name": "edit", "step": "val", "id": int(p[1]), "field": p[2]}
        return await send(update, context, "أرسل القيمة الجديدة (أرسل - لتفريغ المصدر/التصنيف):", KB([ABACK]))
    if a == "del":
        return await send(update, context, "تأكيد حذف العنصر؟", KB([[B("🗑 نعم، احذف", callback_data=f"a:delc:{p[1]}"), B("إلغاء", callback_data=f"a:ci:{p[1]}")]]))
    if a == "delc":
        r = Q("SELECT section FROM items WHERE id=?", (int(p[1]),))
        if r: X("DELETE FROM items WHERE id=?", (int(p[1]),)); X("DELETE FROM favs WHERE item_id=?", (int(p[1]),)); alog(uid, f"حذف عنصر #{p[1]}")
        return await admin_cb(update, context, ["cs", r[0]["section"] if r else "azkar_morning", "0"])
    if a == "add":
        ud["flow"] = {"name": "add", "step": "text", "key": p[1], "d": {}}
        return await send(update, context, "أرسل نص الذكر/الآية/الحديث:", KB([ABACK]))
    # الرسائل المجدولة
    if a == "sm":
        rows_db = Q("SELECT * FROM scheduled WHERE done=0 ORDER BY id")
        rows = [[B(f"🗑 #{r['id']} {'يومي ' + r['hhmm'] if r['daily'] else r['day'] + ' ' + r['hhmm']} — {prev(r['text'], 18)}", callback_data=f"a:smd:{r['id']}")] for r in rows_db]
        rows += [[B("➕ جدولة رسالة جديدة", callback_data="a:sma")], ABACK]
        return await send(update, context, "⏰ <b>الرسائل المجدولة</b> (بتوقيت القاهرة)\nاضغط على رسالة لحذفها:", KB(rows))
    if a == "sma":
        ud["flow"] = {"name": "sm", "step": "when"}
        return await send(update, context, "أرسل الموعد:\n• <code>08:30</code> ← يومياً كل يوم\n• <code>2026-12-01 20:00</code> ← مرة واحدة", KB([ABACK]))
    if a == "smd":
        X("DELETE FROM scheduled WHERE id=?", (int(p[1]),)); alog(uid, f"حذف رسالة مجدولة #{p[1]}")
        return await admin_cb(update, context, ["sm"])
    # الاشتراك بالقناة
    if a == "fs":
        ch, fo = gs("channel"), gs("force_sub") == "1"
        txt = (f"📣 <b>اشتراك القناة</b>\n\nالقناة: {esc(ch) if ch else 'غير محددة'}\nالوضع: "
               f"{'<b>إجباري</b> (لا يستخدم البوت إلا المشترك)' if fo else '<b>اختياري</b> (زر دعوة في القائمة)'}\n\n"
               "⚠️ يجب أن يكون البوت أدمن في القناة ليتحقق من الاشتراك.")
        rows = [[B("📝 ضبط القناة", callback_data="a:fsc")]]
        if ch: rows.append([B("🔓 جعله اختيارياً" if fo else "🔒 جعله إجبارياً", callback_data="a:fst"), B("🗑 إزالة القناة", callback_data="a:fsd")])
        return await send(update, context, txt, KB(rows + [ABACK]))
    if a == "fsc":
        ud["flow"] = {"name": "fsc", "step": "ch"}
        return await send(update, context, "أرسل يوزر القناة مثل <code>@mychannel</code>:", KB([ABACK]))
    if a == "fst":
        ss("force_sub", "0" if gs("force_sub") == "1" else "1"); alog(uid, "تبديل وضع الاشتراك الإجباري")
        return await admin_cb(update, context, ["fs"])
    if a == "fsd":
        ss("channel", ""); ss("force_sub", "0"); alog(uid, "إزالة القناة"); return await admin_cb(update, context, ["fs"])

# ───────────────────────── خطوات الإدخال للأدمن ─────────────────────────
async def process_flow(update, context):
    ud = context.user_data; f = ud["flow"]; m = update.effective_message; uid = update.effective_user.id
    t = (m.text or "").strip(); n = f["name"]; st = f["step"]
    async def say(text, kb=None): await m.reply_text(text, reply_markup=kb or KB([ABACK]), parse_mode="HTML")
    done = lambda: ud.pop("flow", None)

    if n == "bc":
        f["src"] = (m.chat_id, m.message_id); f["step"] = "confirm"
        return await say(f"سيتم إرسال هذه الرسالة إلى <b>{len(audience(f['aud']))}</b> مستخدم ({AUD[f['aud']]}). تأكيد؟",
                         KB([[B("✅ إرسال الآن", callback_data="a:bcgo"), B("❌ إلغاء", callback_data="a:home")]]))
    if n in ("notify", "ban", "unban"):
        if st == "id":
            if not t.lstrip("-").isdigit() or not user(int(t)): return await say("ID غير صحيح أو المستخدم غير موجود. حاول مرة أخرى:")
            tid = int(t)
            if n in ("ban", "unban"):
                X("UPDATE users SET banned=? WHERE id=?", (1 if n == "ban" else 0, tid)); alog(uid, f"{'حظر' if n=='ban' else 'فك حظر'} {tid}"); done()
                return await say(f"تم {'حظر' if n=='ban' else 'فك حظر'} المستخدم {tid} ✅")
            f["tid"] = tid; f["step"] = "msg"; return await say("أرسل الرسالة المراد إرسالها له:")
        ok = await safe_send(context.bot, f["tid"], copy=(m.chat_id, m.message_id)); alog(uid, f"إشعار إلى {f['tid']}: {'نجح' if ok else 'فشل'}"); done()
        return await say("تم الإرسال ✅" if ok else "تعذّر الإرسال (ربما أوقف المستخدم البوت).")
    if n == "add":
        d = f["d"]
        if st == "text": d["text"] = t; f["step"] = "source"; return await say("أرسل المصدر (أو - لتخطيه):")
        if st == "source": d["source"] = "" if t == "-" else t; f["step"] = "repeat"; return await say("أرسل عدد التكرار (رقم، 1 إن لم يكن هناك تكرار):")
        if st == "repeat":
            if not t.isdigit(): return await say("أرسل رقماً صحيحاً:")
            d["repeat"] = int(t); f["step"] = "cat"
            cats = [c["cat"] for c in cats_of(f["key"])]
            return await say("أرسل التصنيف (أو - بدون تصنيف)." + (f"\nالتصنيفات الحالية: {esc('، '.join(cats))}" if cats else ""))
        if st == "cat":
            cat = "" if t == "-" else t
            if not cat and cats_of(f["key"]): cat = "عام"
            iid = X("INSERT INTO items(section,cat,text,source,repeat) VALUES(?,?,?,?,?)", (f["key"], cat, d["text"], d["source"], d["repeat"]))
            alog(uid, f"إضافة عنصر #{iid} إلى {f['key']}"); done()
            return await say("✅ تمت الإضافة.", KB([[B("📚 المحتوى", callback_data=f"a:cs:{f['key']}:0")], ABACK]))
    if n == "edit":
        fld = f["field"]
        if fld == "repeat":
            if not t.isdigit(): return await say("أرسل رقماً صحيحاً:")
            val = int(t)
        else: val = "" if (t == "-" and fld in ("source", "cat")) else t
        X(f"UPDATE items SET {fld}=? WHERE id=?", (val, f["id"])); alog(uid, f"تعديل {fld} للعنصر #{f['id']}"); done()
        return await say("✅ تم التعديل.", KB([[B("↩️ العنصر", callback_data=f"a:ci:{f['id']}")], ABACK]))
    if n == "sadd":
        key = "x%d" % int(time.time()); pos = (Q("SELECT COALESCE(MAX(pos),0) FROM sections")[0][0]) + 1
        X("INSERT INTO sections(key,title,kind,builtin,pos) VALUES(?,?,'content',0,?)", (key, t, pos)); alog(uid, f"إضافة قسم {t}"); done()
        return await say(f"✅ تم إنشاء القسم «{esc(t)}». أضف إليه محتوى:", KB([[B("📚 إدارة المحتوى", callback_data=f"a:cs:{key}:0")], ABACK]))
    if n == "srn":
        X("UPDATE sections SET title=? WHERE key=?", (t, f["key"])); alog(uid, f"تغيير اسم القسم {f['key']} إلى {t}"); done()
        return await say("✅ تم تغيير الاسم.")
    if n == "sm":
        if st == "when":
            try:
                if len(t) == 5: datetime.strptime(t, "%H:%M"); f["hhmm"], f["day"], f["daily"] = t, "", 1
                else: dd = datetime.strptime(t, "%Y-%m-%d %H:%M"); f["hhmm"], f["day"], f["daily"] = dd.strftime("%H:%M"), dd.strftime("%Y-%m-%d"), 0
            except ValueError: return await say("صيغة غير صحيحة. مثال: <code>08:30</code> أو <code>2026-12-01 20:00</code>")
            f["step"] = "text"; return await say("أرسل نص الرسالة (سترسل للجميع):")
        sid = X("INSERT INTO scheduled(hhmm,day,text,daily) VALUES(?,?,?,?)", (f["hhmm"], f["day"], t, f["daily"])); alog(uid, f"جدولة رسالة #{sid}"); done()
        return await say("✅ تمت الجدولة.", KB([[B("⏰ المجدولة", callback_data="a:sm")], ABACK]))
    if n == "fsc":
        if not t.startswith("@") or " " in t: return await say("أرسل اليوزر بالشكل <code>@mychannel</code>:")
        ss("channel", t); alog(uid, f"ضبط القناة {t}"); done(); return await say("✅ تم ضبط القناة.", KB([[B("📣 الإعدادات", callback_data="a:fs")]]))

# ───────────────────────── الأوامر والرسائل ─────────────────────────
async def cmd_start(update, context):
    if await gate(update, context): await show_menu(update, context)

async def cmd_admin(update, context):
    if not await gate(update, context): return
    if is_admin(update.effective_user.id): await send(update, context, "🛠 <b>لوحة التحكم</b>", admin_kb())

async def cmd_cancel(update, context):
    context.user_data.pop("flow", None); await update.effective_message.reply_text("تم الإلغاء.")

async def on_msg(update, context):
    if not await gate(update, context): return
    if is_admin(update.effective_user.id) and context.user_data.get("flow"):
        return await process_flow(update, context)
    await update.effective_message.reply_text("اضغط /start لعرض القائمة 🌙")

# ───────────────────────── المهام الدورية (كل دقيقة) ─────────────────────────
_sent, _sent_day = set(), None
def once(k):
    if k in _sent: return False
    _sent.add(k); return True

def hadith_today():
    its = Q("SELECT * FROM items WHERE section='hadith' ORDER BY id")
    if not its: return None
    it = its[date.today().toordinal() % len(its)]
    return f"📜 حديث اليوم\n\n{it['text']}\n\n📚 {it['source']}" if it["source"] else f"📜 حديث اليوم\n\n{it['text']}"

async def tick(context):
    global _sent_day
    now = datetime.now(TZ); today = now.date(); bot = context.bot
    if _sent_day != today: _sent.clear(); _sent_day = today
    # تذكير الصلاة
    by = {}
    for r in Q("SELECT id,city,remind_min FROM users WHERE city IS NOT NULL AND remind_min>0 AND banned=0 AND bot_blocked=0"):
        by.setdefault(r["city"], []).append(r)
    for ci, us in by.items():
        try: t = await timings(ci, today)
        except Exception: continue
        for k, name in PR5:
            h, mi = map(int, t[k][:5].split(":")); pt = datetime.combine(today, dtime(h, mi), TZ)
            for r in us:
                diff = (now - (pt - timedelta(minutes=r["remind_min"]))).total_seconds()
                if 0 <= diff < 120 and once(("p", r["id"], k)):
                    await safe_send(bot, r["id"], f"🔔 تبقّى {r['remind_min']} دقيقة على أذان {name}")
    # تذكير الورد
    if now.minute < 2:
        for r in Q("SELECT id FROM users WHERE wird_hour=? AND wird_target>0 AND banned=0 AND bot_blocked=0", (now.hour,)):
            if once(("w", r["id"])): await safe_send(bot, r["id"], "📖 حان وقت وردك اليومي من القرآن، تقبّل الله منك 🌿")
        if now.hour == 8 and once(("h",)):
            txt = hadith_today(); ids = [r[0] for r in Q("SELECT id FROM users WHERE daily_hadith=1 AND banned=0 AND bot_blocked=0")]
            if txt and ids: bg(mass_send(bot, ids, text=txt))
        if now.hour == 20 and once(("f",)):
            r = fasting_reasons(today + timedelta(days=1))
            if r:
                ids = [x[0] for x in Q("SELECT id FROM users WHERE fast_remind=1 AND banned=0 AND bot_blocked=0")]
                bg(mass_send(bot, ids, text=f"🌙 تذكير: غداً يوم مستحب الصيام ({'، '.join(r)}).\nنوِ الصيام من الليل 🤍"))
    # الرسائل المجدولة
    for s in Q("SELECT * FROM scheduled WHERE done=0"):
        if s["daily"]:
            if now.strftime("%H:%M") == s["hhmm"] and once(("s", s["id"])): bg(mass_send(bot, audience("all"), text=s["text"]))
        else:
            if datetime.strptime(f"{s['day']} {s['hhmm']}", "%Y-%m-%d %H:%M").replace(tzinfo=TZ) <= now:
                X("UPDATE scheduled SET done=1 WHERE id=?", (s["id"],)); bg(mass_send(bot, audience("all"), text=s["text"]))

async def post_init(app):
    await app.bot.set_my_commands([BotCommand("start", "القائمة الرئيسية"), BotCommand("admin", "لوحة التحكم (للمشرف)"), BotCommand("cancel", "إلغاء العملية")])

def main():
    init_db()
    app = Application.builder().token(TOKEN).post_init(post_init).build()
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("admin", cmd_admin))
    app.add_handler(CommandHandler("cancel", cmd_cancel))
    app.add_handler(CallbackQueryHandler(cb))
    app.add_handler(MessageHandler(filters.LOCATION, on_location))
    app.add_handler(MessageHandler(filters.ALL & ~filters.COMMAND & ~filters.LOCATION, on_msg))
    app.job_queue.run_repeating(tick, interval=60, first=10)
    log.info("Bot started"); app.run_polling(allowed_updates=Update.ALL_TYPES)

if __name__ == "__main__":
    main()
