const TelegramBot = require("node-telegram-bot-api");
const {
  listAccounts,
  getSettings,
  updateSettings,
  removeAccount: dbRemoveAccount,
  mapTelegramMessageToWA,
  getWAFromTelegramMessage,
} = require("./db");
const { startAccount, sendText, isConnected } = require("./waAccount");

const pendingPhoneRequest = new Set(); // ownerChatId بانتظار إرسال رقم

function typeEmoji(type) {
  return (
    {
      text: "💬",
      image: "🖼",
      video: "🎞",
      document: "📄",
      voice: "🎤",
      audio: "🎵",
      sticker: "🌟",
      deleted: "🗑",
      edited: "✏️",
    }[type] || "📩"
  );
}

function mainMenu() {
  return {
    reply_markup: {
      inline_keyboard: [
        [{ text: "➕ ربط حساب واتساب جديد", callback_data: "link_new" }],
        [{ text: "📋 الحسابات المرتبطة", callback_data: "list_accounts" }],
        [{ text: "⏸️ إيقاف / ▶️ استئناف إشعارات", callback_data: "pause_menu" }],
        [{ text: "🔔 أنواع الإشعارات", callback_data: "types_menu" }],
      ],
    },
  };
}

function initBot({ token, ownerId }) {
  const bot = new TelegramBot(token, { polling: true });

  const isOwner = (msg) => String(msg.from.id) === String(ownerId);

  bot.onText(/\/start/, (msg) => {
    if (!isOwner(msg)) return bot.sendMessage(msg.chat.id, "البوت ده خاص، مش ليك 🙅");
    bot.sendMessage(
      msg.chat.id,
      "أهلاً بيك 👋\nده بوت ربط حسابك على واتساب بتيليجرام.\nاختار من القايمة:",
      mainMenu()
    );
  });

  bot.onText(/\/menu/, (msg) => {
    if (!isOwner(msg)) return;
    bot.sendMessage(msg.chat.id, "القايمة الرئيسية:", mainMenu());
  });

  // ===== الأزرار =====
  bot.on("callback_query", async (query) => {
    const chatId = query.message.chat.id;
    if (String(query.from.id) !== String(ownerId)) {
      return bot.answerCallbackQuery(query.id, { text: "مش مسموح ليك" });
    }
    const data = query.data;

    if (data === "link_new") {
      pendingPhoneRequest.add(chatId);
      await bot.sendMessage(chatId, "ابعتلي رقم الواتساب اللي عايز تربطه (بالكود الدولي، مثال: 201012345678):");
    } else if (data === "list_accounts") {
      const accounts = await listAccounts();
      if (accounts.length === 0) {
        await bot.sendMessage(chatId, "مفيش حسابات مرتبطة لسه.");
      } else {
        for (const acc of accounts) {
          const status = isConnected(acc.accountId) ? "🟢 متصل" : "🔴 غير متصل";
          await bot.sendMessage(chatId, `📱 ${acc.phoneNumber || acc.accountId}\nالحالة: ${status}`, {
            reply_markup: {
              inline_keyboard: [[{ text: "🗑 شيل الحساب ده", callback_data: `remove_${acc.accountId}` }]],
            },
          });
        }
      }
    } else if (data.startsWith("remove_")) {
      const accountId = data.replace("remove_", "");
      await dbRemoveAccount(accountId);
      await bot.sendMessage(chatId, "✅ اتشال الحساب. لو عايز تربطه تاني استخدم ➕ ربط حساب جديد.");
    } else if (data === "pause_menu") {
      const accounts = await listAccounts();
      const buttons = await Promise.all(
        accounts.map(async (acc) => {
          const s = await getSettings(acc.accountId);
          const label = `${acc.phoneNumber || acc.accountId} — ${s.paused ? "متوقف ⏸️" : "شغال ▶️"}`;
          return [{ text: label, callback_data: `toggle_pause_${acc.accountId}` }];
        })
      );
      await bot.sendMessage(chatId, "دوس على الحساب عشان توقفه أو تشغله:", {
        reply_markup: { inline_keyboard: buttons.length ? buttons : [[{ text: "لا يوجد حسابات", callback_data: "noop" }]] },
      });
    } else if (data.startsWith("toggle_pause_")) {
      const accountId = data.replace("toggle_pause_", "");
      const s = await getSettings(accountId);
      await updateSettings(accountId, { paused: !s.paused });
      await bot.answerCallbackQuery(query.id, { text: s.paused ? "اتشغل ✅" : "اتوقف ⏸️" });
    } else if (data === "types_menu") {
      const accounts = await listAccounts();
      for (const acc of accounts) {
        const s = await getSettings(acc.accountId);
        await bot.sendMessage(chatId, `أنواع الإشعارات لحساب ${acc.phoneNumber || acc.accountId}:`, {
          reply_markup: {
            inline_keyboard: [
              [{ text: `💬 نصوص: ${s.notifyText ? "✅" : "❌"}`, callback_data: `t_text_${acc.accountId}` }],
              [{ text: `🖼 ميديا (صور/فيديو/مستندات): ${s.notifyMedia ? "✅" : "❌"}`, callback_data: `t_media_${acc.accountId}` }],
              [{ text: `🎤 رسائل صوتية: ${s.notifyVoice ? "✅" : "❌"}`, callback_data: `t_voice_${acc.accountId}` }],
              [{ text: `✏️ تعديل الرسائل: ${s.notifyEdited ? "✅" : "❌"}`, callback_data: `t_edited_${acc.accountId}` }],
              [{ text: `🗑 حذف الرسائل: ${s.notifyDeleted ? "✅" : "❌"}`, callback_data: `t_deleted_${acc.accountId}` }],
            ],
          },
        });
      }
    } else if (data.startsWith("t_")) {
      const [, key, accountId] = data.match(/^t_([a-z]+)_(.+)$/);
      const map = { text: "notifyText", media: "notifyMedia", voice: "notifyVoice", edited: "notifyEdited", deleted: "notifyDeleted" };
      const field = map[key];
      const s = await getSettings(accountId);
      await updateSettings(accountId, { [field]: !s[field] });
      await bot.answerCallbackQuery(query.id, { text: "اتحدّث ✅" });
    }

    bot.answerCallbackQuery(query.id).catch(() => {});
  });

  // ===== استقبال رقم الهاتف بعد الضغط على "ربط حساب جديد" =====
  bot.on("message", async (msg) => {
    if (!isOwner(msg)) return;
    const chatId = msg.chat.id;

    // لو في انتظار رقم هاتف
    if (pendingPhoneRequest.has(chatId) && msg.text) {
      pendingPhoneRequest.delete(chatId);
      const phoneNumber = msg.text.trim();
      const accountId = phoneNumber.replace(/[^0-9]/g, "");

      await bot.sendMessage(chatId, "⏳ بطلب كود الإقران من واتساب...");

      try {
        await startAccount(accountId, phoneNumber, {
          onPairingCode: async (code) => {
            await bot.sendMessage(
              chatId,
              `🔑 كود الإقران بتاعك: \`${code}\`\n\nافتح واتساب > الإعدادات > الأجهزة المرتبطة > ربط جهاز > ربط برقم الهاتف، واكتب الكود ده.`,
              { parse_mode: "Markdown" }
            );
          },
          onNotify: (payload) => deliverNotification(bot, chatId, payload),
          onStatus: (text) => bot.sendMessage(chatId, text),
        });
      } catch (e) {
        await bot.sendMessage(chatId, `❌ حصل خطأ: ${e.message}`);
      }
      return;
    }

    // لو المالك بيرد على رسالة متحولة من واتساب -> نبعتها تاني للشخص على واتساب
    if (msg.reply_to_message) {
      const mapping = await getWAFromTelegramMessage(msg.reply_to_message.message_id);
      if (mapping && msg.text) {
        try {
          await sendText(mapping.accountId, mapping.waJid, msg.text);
          await bot.sendMessage(chatId, "✅ اتبعتت على واتساب");
        } catch (e) {
          await bot.sendMessage(chatId, `❌ فشل الإرسال: ${e.message}`);
        }
      }
    }
  });

  return bot;
}

// يبعت إشعار على تيليجرام بالشكل المناسب (نص/صورة/فيديو/صوت) ويحفظ الماب للرد
async function deliverNotification(bot, chatId, payload) {
  const { accountId, jid, senderName, type, text, mediaBuffer } = payload;
  const header = `${typeEmoji(type)} *${senderName}*\n📱 ${jid.split("@")[0]}`;
  let sentMsg;

  try {
    if (type === "image" && mediaBuffer) {
      sentMsg = await bot.sendPhoto(chatId, mediaBuffer, { caption: `${header}\n${text || ""}`, parse_mode: "Markdown" });
    } else if (type === "video" && mediaBuffer) {
      sentMsg = await bot.sendVideo(chatId, mediaBuffer, { caption: `${header}\n${text || ""}`, parse_mode: "Markdown" });
    } else if (type === "document" && mediaBuffer) {
      sentMsg = await bot.sendDocument(chatId, mediaBuffer, { caption: header, parse_mode: "Markdown" });
    } else if ((type === "voice" || type === "audio") && mediaBuffer) {
      sentMsg = await bot.sendVoice(chatId, mediaBuffer, { caption: header, parse_mode: "Markdown" });
    } else {
      sentMsg = await bot.sendMessage(chatId, `${header}\n\n${text || "(بدون نص)"}`, { parse_mode: "Markdown" });
    }
  } catch (e) {
    sentMsg = await bot.sendMessage(chatId, `${header}\n\n${text || "(تعذر عرض المحتوى)"}`);
  }

  if (sentMsg && jid) {
    await mapTelegramMessageToWA(sentMsg.message_id, jid, accountId).catch(() => {});
  }
}

module.exports = { initBot, deliverNotification };
