"""
بوت تلجرام: لوحة تحكم + قائمة أغاني + نظام طلبات صلاحية
التشغيل:
    pip install python-telegram-bot==21.6
    ضع BOT_TOKEN و OWNER_ID في متغيرات البيئة ثم: python bot.py
"""
import json
import os
from pathlib import Path

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import (Application, CallbackQueryHandler, CommandHandler,
                          ContextTypes, MessageHandler, filters)

TOKEN = os.environ["BOT_TOKEN"]
OWNER_ID = int(os.environ["OWNER_ID"])
DB = Path("data.json")


def load():
    if DB.exists():
        return json.loads(DB.read_text(encoding="utf-8"))
    return {"songs": [], "allowed": []}


def save(d):
    DB.write_text(json.dumps(d, ensure_ascii=False, indent=2), encoding="utf-8")


def is_owner(uid):
    return uid == OWNER_ID


def is_allowed(uid):
    return is_owner(uid) or uid in load()["allowed"]


def songs_text(d):
    if not d["songs"]:
        return "القائمة فاضية."
    return "\n".join(f"{i}. {s['name']}" for i, s in enumerate(d["songs"], 1))


async def play_in_game(song: dict):
    """
    نقطة الربط مع اللعبة. هنا هتحط الكود اللي يشغل الأغنية جوه اللعبة
    (مثلاً عبر محاكي + ميكروفون افتراضي). song['file_id'] هو ملف التلجرام.
    """
    print("PLAY:", song["name"])


def panel():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("➕ إضافة أغنية", callback_data="add")],
        [InlineKeyboardButton("📜 القائمة", callback_data="list"),
         InlineKeyboardButton("🗑 حذف أغنية", callback_data="del")],
        [InlineKeyboardButton("👥 المسموح لهم", callback_data="users")],
    ])


async def start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    if is_owner(uid):
        await update.message.reply_text("لوحة التحكم 🎛", reply_markup=panel())
    elif is_allowed(uid):
        await update.message.reply_text("أنت مسموح لك. اكتب /list لعرض الأغاني.")
    else:
        kb = InlineKeyboardMarkup(
            [[InlineKeyboardButton("📩 طلب استخدام البوت", callback_data="req")]])
        await update.message.reply_text("البوت خاص. ابعت طلب وانتظر الموافقة.", reply_markup=kb)


async def list_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not is_allowed(update.effective_user.id):
        return
    await update.message.reply_text(songs_text(load()))


async def play_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not is_owner(update.effective_user.id):
        return
    d = load()
    try:
        n = int(ctx.args[0])
        song = d["songs"][n - 1]
    except (IndexError, ValueError):
        await update.message.reply_text("استخدم: /play رقم_الأغنية")
        return
    await play_in_game(song)
    await update.message.reply_text(f"▶️ تشغيل: {song['name']}")


async def on_button(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    uid = q.from_user.id
    data = q.data
    await q.answer()
    d = load()

    if data == "req":
        kb = InlineKeyboardMarkup([[
            InlineKeyboardButton("✅ قبول", callback_data=f"ok:{uid}"),
            InlineKeyboardButton("❌ رفض", callback_data=f"no:{uid}")]])
        name = q.from_user.full_name
        await ctx.bot.send_message(
            OWNER_ID, f"طلب جديد من {name} (ID: {uid})", reply_markup=kb)
        await q.edit_message_text("تم إرسال طلبك ✅")
        return

    if not is_owner(uid):
        return

    if data.startswith(("ok:", "no:")):
        action, target = data.split(":")
        target = int(target)
        if action == "ok":
            if target not in d["allowed"]:
                d["allowed"].append(target)
                save(d)
            await ctx.bot.send_message(target, "تم قبول طلبك ✅ اكتب /start")
            await q.edit_message_text(f"تم قبول {target}")
        else:
            await ctx.bot.send_message(target, "تم رفض طلبك ❌")
            await q.edit_message_text(f"تم رفض {target}")
    elif data == "add":
        ctx.user_data["adding"] = True
        await q.message.reply_text(
            "ابعت الأغنية كملف صوت. لو عايز اسم معين اكتبه في الكابشن.")
    elif data == "list":
        await q.message.reply_text(songs_text(d))
    elif data == "del":
        if not d["songs"]:
            await q.message.reply_text("القائمة فاضية.")
            return
        kb = InlineKeyboardMarkup([[InlineKeyboardButton(
            f"{i}. {s['name']}", callback_data=f"rm:{i - 1}")]
            for i, s in enumerate(d["songs"], 1)])
        await q.message.reply_text("اختار الأغنية للحذف:", reply_markup=kb)
    elif data.startswith("rm:"):
        i = int(data.split(":")[1])
        if 0 <= i < len(d["songs"]):
            gone = d["songs"].pop(i)
            save(d)
            await q.edit_message_text(f"تم حذف: {gone['name']}")
    elif data == "users":
        txt = "\n".join(map(str, d["allowed"])) or "لا يوجد أحد."
        kb = InlineKeyboardMarkup([[InlineKeyboardButton(
            f"إزالة {u}", callback_data=f"rmu:{u}")] for u in d["allowed"]])
        await q.message.reply_text(f"المسموح لهم:\n{txt}", reply_markup=kb)
    elif data.startswith("rmu:"):
        u = int(data.split(":")[1])
        if u in d["allowed"]:
            d["allowed"].remove(u)
            save(d)
        await q.edit_message_text(f"تمت إزالة {u}")


async def on_audio(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not is_owner(update.effective_user.id):
        return
    m = update.message
    media = m.audio or m.voice or m.document
    if media is None:
        return
    name = (m.caption
            or getattr(media, "title", None)
            or getattr(media, "file_name", None)
            or "بدون اسم")
    d = load()
    d["songs"].append({"name": name, "file_id": media.file_id})
    save(d)
    await m.reply_text(f"تمت إضافة: {name}\n\n{songs_text(d)}", reply_markup=panel())


def main():
    app = Application.builder().token(TOKEN).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("list", list_cmd))
    app.add_handler(CommandHandler("play", play_cmd))
    app.add_handler(CallbackQueryHandler(on_button))
    app.add_handler(MessageHandler(
        filters.AUDIO | filters.VOICE | filters.Document.AUDIO, on_audio))
    app.run_polling()


if __name__ == "__main__":
    main()
