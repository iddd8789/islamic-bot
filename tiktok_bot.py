# -*- coding: utf-8 -*-
"""
بوت تيليجرام: تبعتله لينك فيديو تيك توك، يسألك تحبه فيديو ولا MP3، ويبعتهولك.

- فيديو: أعلى جودة متاحة من غير علامة مائية (1080p لما تكون متاحة).
- MP3: الصوت من الفيديو.
- بيشتغل في الشات الخاص والجروبات.
- التوكن من متغير البيئة TIKTOK_BOT_TOKEN (مش مكتوب في الكود).

طريقة التحميل:
1) tikwm API (بيرجع نسخة من غير علامة مائية + لينك الصوت).
2) لو فشلت، yt-dlp كخطة بديلة.
"""

import asyncio
import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import urllib.parse
import urllib.request
import uuid
from collections import defaultdict

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, InputFile, Update
from telegram.constants import ChatAction
from telegram.error import BadRequest, TelegramError
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

logging.basicConfig(
    format="%(asctime)s %(levelname)s %(name)s %(message)s", level=logging.INFO
)
logging.getLogger("httpx").setLevel(logging.WARNING)
logger = logging.getLogger("tiktok-bot")

BOT_TOKEN = os.environ.get("TIKTOK_BOT_TOKEN", "").strip()

MAX_UPLOAD = 50 * 1024 * 1024
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

# ---------------------------------------------------------------------------
# استخراج اللينك من الرسالة
# ---------------------------------------------------------------------------

URL_RE = re.compile(
    r"https?://(?:www\.|m\.|vm\.|vt\.)?tiktok\.com/[^\s<>\"']+", re.IGNORECASE
)


def extract_url(text: str):
    m = URL_RE.search(text or "")
    if not m:
        return None
    return m.group(0).rstrip(").,،؛;")


# ---------------------------------------------------------------------------
# تحميل من تيك توك
# ---------------------------------------------------------------------------


def _http_json(url: str, timeout: int = 30):
    req = urllib.request.Request(
        url, headers={"User-Agent": UA, "Referer": "https://www.tikwm.com/"}
    )
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8", "replace"))


def _download(url: str, path: str, timeout: int = 180):
    req = urllib.request.Request(
        url, headers={"User-Agent": UA, "Referer": "https://www.tikwm.com/"}
    )
    with urllib.request.urlopen(req, timeout=timeout) as r, open(path, "wb") as f:
        shutil.copyfileobj(r, f)
    return os.path.getsize(path)


def fetch_via_tikwm(url: str):
    api = "https://www.tikwm.com/api/?url=%s&hd=1" % urllib.parse.quote(url, safe="")
    data = _http_json(api)
    if data.get("code") != 0 or not data.get("data"):
        raise RuntimeError(data.get("msg") or "tikwm failed")
    d = data["data"]
    title = (d.get("title") or "").strip()
    if d.get("images"):
        return {
            "images": [
                u if u.startswith("http") else "https://www.tikwm.com" + u
                for u in d["images"]
            ],
            "title": title,
            "duration": 0,
            "music": None,
            "video": None,
            "size": 0,
        }
    video = d.get("hdplay") or d.get("play")
    if not video:
        raise RuntimeError("no video url")
    if video.startswith("/"):
        video = "https://www.tikwm.com" + video
    music = d.get("music") or None
    if music and music.startswith("/"):
        music = "https://www.tikwm.com" + music
    return {
        "video": video,
        "music": music,
        "title": title,
        "duration": int(d.get("duration") or 0),
        "size": int(d.get("hd_size") or d.get("size") or 0),
        "images": None,
    }


def fetch_via_ytdlp(url: str, workdir: str):
    import yt_dlp

    opts = {
        "outtmpl": os.path.join(workdir, "%(id)s.%(ext)s"),
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "format": "bv*+ba/b",
        "merge_output_format": "mp4",
    }
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=True)
        path = ydl.prepare_filename(info)
        if not os.path.exists(path):
            base = os.path.splitext(path)[0]
            for ext in (".mp4", ".mkv", ".webm"):
                if os.path.exists(base + ext):
                    path = base + ext
                    break
    return {
        "video_path": path,
        "title": (info.get("title") or "").strip(),
        "duration": int(info.get("duration") or 0),
        "music": None,
        "images": None,
    }


def extract_mp3(video_path: str, workdir: str) -> str:
    out = os.path.join(workdir, "audio.mp3")
    subprocess.run(
        ["ffmpeg", "-y", "-i", video_path, "-vn", "-c:a", "libmp3lame",
         "-b:a", "192k", "-ar", "44100", out],
        check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    return out


def prepare_video(url: str, workdir: str):
    last_err = None
    try:
        info = fetch_via_tikwm(url)
        if info.get("images"):
            return {"images": info["images"], "title": info["title"]}
        path = os.path.join(workdir, "video.mp4")
        _download(info["video"], path)
        return {"path": path, "title": info["title"], "duration": info["duration"]}
    except Exception as e:  # noqa: BLE001
        last_err = e
        logger.warning("tikwm failed: %s", e)
    try:
        info = fetch_via_ytdlp(url, workdir)
        return {"path": info["video_path"], "title": info["title"], "duration": info["duration"]}
    except Exception as e:  # noqa: BLE001
        logger.warning("yt-dlp failed: %s", e)
        last_err = e
    raise RuntimeError(str(last_err) if last_err else "download failed")


def prepare_audio(url: str, workdir: str):
    try:
        info = fetch_via_tikwm(url)
        if info.get("music"):
            path = os.path.join(workdir, "audio.mp3")
            _download(info["music"], path)
            if os.path.getsize(path) > 1000:
                return {"path": path, "title": info["title"], "duration": info["duration"]}
    except Exception as e:  # noqa: BLE001
        logger.warning("tikwm audio failed: %s", e)
    v = prepare_video(url, workdir)
    if v.get("images"):
        raise RuntimeError("post has no audio")
    path = extract_mp3(v["path"], workdir)
    return {"path": path, "title": v["title"], "duration": v["duration"]}


# ---------------------------------------------------------------------------
# البوت
# ---------------------------------------------------------------------------

PENDING = {}
PENDING_TTL = 7200
USER_BUSY = defaultdict(bool)

HELP_TEXT = (
    "ابعتلي لينك فيديو من تيك توك، وأنا أسألك تحبه فيديو ولا MP3 وأبعتهولك.\n\n"
    "مثال:\n"
    "https://www.tiktok.com/@user/video/123456789\n\n"
    "الفيديو بينزل بأعلى جودة ومن غير علامة مائية."
)


def _clean_pending():
    now = time.time()
    for k in [k for k, v in PENDING.items() if now - v["ts"] > PENDING_TTL]:
        PENDING.pop(k, None)


def _make_payload(action: str, url: str):
    """نحط اللينك نفسه في زر الاختيار لو صغير، عشان يفضل شغال لو السيرفر عمل restart."""
    direct = action + "|" + url
    if len(direct.encode("utf-8")) <= 64:
        return direct
    key = uuid.uuid4().hex[:12]
    PENDING[key] = {"url": url, "ts": time.time()}
    return action + "|#" + key


def _resolve_payload(data: str):
    action, _, rest = (data or "").partition("|")
    if action not in ("v", "a") or not rest:
        return None, None
    if rest.startswith("#"):
        item = PENDING.get(rest[1:])
        return action, (item["url"] if item else None)
    return action, rest


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.effective_message.reply_text("أهلاً 👋\n" + HELP_TEXT)


async def cmd_help(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.effective_message.reply_text(HELP_TEXT)


async def on_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.effective_message
    if not msg:
        return
    url = extract_url(msg.text or msg.caption or "")
    if not url:
        if update.effective_chat and update.effective_chat.type == "private":
            await msg.reply_text(HELP_TEXT)
        return

    _clean_pending()
    kb = InlineKeyboardMarkup(
        [[
            InlineKeyboardButton("🎬 فيديو", callback_data=_make_payload("v", url)),
            InlineKeyboardButton("🎵 MP3", callback_data=_make_payload("a", url)),
        ]]
    )
    await msg.reply_text(
        "تحب أبعتهولك إيه؟",
        reply_markup=kb,
        do_quote=update.effective_chat.type != "private",
    )


async def on_choice(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    action, url = _resolve_payload(q.data or "")
    if not action:
        await q.edit_message_text("حصلت مشكلة في الاختيار، ابعت اللينك تاني 🙏")
        return
    if not url:
        await q.edit_message_text("اللينك ده انتهت صلاحيته، ابعتهولي تاني 🙏")
        return

    user_id = q.from_user.id
    if USER_BUSY[user_id]:
        await q.edit_message_text("لسه بجهز اللي قبله، استنى ثانية 🙏")
        return

    USER_BUSY[user_id] = True
    want_audio = action == "a"
    chat_id = q.message.chat_id
    await q.edit_message_text("بجهز الملف... ⏳")

    workdir = tempfile.mkdtemp(prefix="tt_")
    try:
        await context.bot.send_chat_action(
            chat_id, ChatAction.UPLOAD_VOICE if want_audio else ChatAction.UPLOAD_VIDEO
        )
        if want_audio:
            res = await asyncio.to_thread(prepare_audio, url, workdir)
            if os.path.getsize(res["path"]) > MAX_UPLOAD:
                raise RuntimeError("too_big")
            title = (res.get("title") or "تيك توك").strip()[:60] or "تيك توك"
            with open(res["path"], "rb") as f:
                await context.bot.send_audio(
                    chat_id=chat_id,
                    audio=InputFile(f, filename="tiktok.mp3"),
                    title=title,
                    performer="TikTok",
                    duration=res.get("duration") or None,
                    caption="تم التحميل ✅",
                )
        else:
            res = await asyncio.to_thread(prepare_video, url, workdir)
            if res.get("images"):
                imgs = res["images"][:10]
                files = []
                for i, u in enumerate(imgs):
                    p = os.path.join(workdir, "img%d.jpg" % i)
                    await asyncio.to_thread(_download, u, p)
                    files.append(p)
                if len(files) == 1:
                    with open(files[0], "rb") as f:
                        await context.bot.send_photo(
                            chat_id, InputFile(f, filename="tiktok.jpg"), caption="تم التحميل ✅"
                        )
                else:
                    from telegram import InputMediaPhoto

                    handles = [open(p, "rb") for p in files]
                    try:
                        await context.bot.send_media_group(
                            chat_id, [InputMediaPhoto(h) for h in handles]
                        )
                    finally:
                        for h in handles:
                            h.close()
            else:
                path = res["path"]
                size = os.path.getsize(path)
                if size > MAX_UPLOAD:
                    kb = InlineKeyboardMarkup(
                        [[InlineKeyboardButton("🎵 ابعته MP3", callback_data=_make_payload("a", url))]]
                    )
                    await q.edit_message_text(
                        "الفيديو أكبر من 50 ميجا، وتيليجرام مش بيسمح للبوتات تبعت أكبر من كده 🙏\n"
                        "تحب أبعتهولك MP3؟",
                        reply_markup=kb,
                    )
                    return
                title = (res.get("title") or "").strip()
                caption = "تم التحميل ✅" if not title else "تم التحميل ✅\n" + title[:180]
                try:
                    with open(path, "rb") as f:
                        await context.bot.send_video(
                            chat_id=chat_id,
                            video=InputFile(f, filename="tiktok.mp4"),
                            caption=caption,
                            duration=res.get("duration") or None,
                            supports_streaming=True,
                        )
                except BadRequest:
                    # بعض نسخ HD بتبقى HEVC ومش كل الأجهزة بتقبلها: جرّب النسخة العادية
                    logger.warning("send_video rejected, retrying with sd")
                    info = await asyncio.to_thread(fetch_via_tikwm, url)
                    sd = os.path.join(workdir, "sd.mp4")
                    await asyncio.to_thread(_download, info["video"], sd)
                    with open(sd, "rb") as f:
                        await context.bot.send_video(
                            chat_id=chat_id,
                            video=InputFile(f, filename="tiktok.mp4"),
                            caption=caption,
                            duration=res.get("duration") or None,
                            supports_streaming=True,
                        )
        try:
            await q.delete_message()
        except TelegramError:
            pass
    except RuntimeError as e:
        if str(e) == "too_big":
            await q.edit_message_text(
                "الملف أكبر من 50 ميجا، وتيليجرام مش بيسمح للبوتات تبعت أكبر من كده 🙏"
            )
        else:
            logger.exception("prepare failed")
            await q.edit_message_text(
                "مقدرتش أحمّل الفيديو ده ☹️\n"
                "ممكن يكون خاص أو محذوف، أو تيك توك رافض الطلب دلوقتي. جرّب لينك تاني."
            )
    except Exception:  # noqa: BLE001
        logger.exception("send failed")
        try:
            await q.edit_message_text("حصلت مشكلة وأنا ببعت الملف ☹️ جرّب تاني.")
        except TelegramError:
            pass
    finally:
        USER_BUSY[user_id] = False
        shutil.rmtree(workdir, ignore_errors=True)


def main():
    if not BOT_TOKEN:
        logger.error("TIKTOK_BOT_TOKEN is not set; TikTok bot not started")
        return
    app = Application.builder().token(BOT_TOKEN).build()
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("help", cmd_help))
    app.add_handler(CallbackQueryHandler(on_choice))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_message))
    logger.info("tiktok bot starting (polling)")
    app.run_polling(allowed_updates=Update.ALL_TYPES, drop_pending_updates=False)


if __name__ == "__main__":
    main()
