const {
  default: makeWASocket,
  useMultiFileAuthState,
  fetchLatestBaileysVersion,
  DisconnectReason,
  downloadMediaMessage,
} = require("@whiskeysockets/baileys");
const pino = require("pino");
const fs = require("fs");

const { restoreIfNeeded, backupToMongo, localAuthPath } = require("./authStore");
const {
  getSettings,
  logEvent,
  upsertAccount,
  removeAccount,
  mapTelegramMessageToWA,
} = require("./db");

const sockets = new Map(); // accountId -> sock
const messageCache = new Map(); // accountId -> Map(msgId -> {jid, type, text, senderName})
const CACHE_LIMIT = 3000; // أقصى عدد رسائل نحتفظ بيها في الذاكرة لكل حساب

function cacheFor(accountId) {
  if (!messageCache.has(accountId)) messageCache.set(accountId, new Map());
  return messageCache.get(accountId);
}

function rememberMessage(accountId, msgId, data) {
  const cache = cacheFor(accountId);
  cache.set(msgId, data);
  if (cache.size > CACHE_LIMIT) {
    const oldestKey = cache.keys().next().value;
    cache.delete(oldestKey);
  }
}

function extractTextAndType(msg) {
  const m = msg.message;
  if (!m) return { type: "unknown", text: "" };
  if (m.conversation) return { type: "text", text: m.conversation };
  if (m.extendedTextMessage) return { type: "text", text: m.extendedTextMessage.text || "" };
  if (m.imageMessage) return { type: "image", text: m.imageMessage.caption || "" };
  if (m.videoMessage) return { type: "video", text: m.videoMessage.caption || "" };
  if (m.documentMessage) return { type: "document", text: m.documentMessage.fileName || "" };
  if (m.audioMessage) return { type: m.audioMessage.ptt ? "voice" : "audio", text: "" };
  if (m.stickerMessage) return { type: "sticker", text: "" };
  return { type: "other", text: "" };
}

function typeAllowed(settings, type) {
  if (settings.paused) return false;
  if (type === "text" && !settings.notifyText) return false;
  if ((type === "image" || type === "video" || type === "document") && !settings.notifyMedia) return false;
  if ((type === "voice" || type === "audio") && !settings.notifyVoice) return false;
  return true;
}

/**
 * يبدأ/يعيد اتصال حساب واتساب ويضبط كل الـ event handlers
 * onPairingCode: callback(code) بتتنده لما يبقى عندنا كود نرسله على تيليجرام
 * onNotify: callback({type, text, accountId, jid, senderName, mediaBuffer, mediaType}) لإرسال إشعار
 * onStatus: callback(statusText) للحالة (اتصل/انقطع)
 */
async function startAccount(accountId, phoneNumber, { onPairingCode, onNotify, onStatus }) {
  await restoreIfNeeded(accountId);
  const authPath = localAuthPath(accountId);
  const { state, saveCreds } = await useMultiFileAuthState(authPath);
  const { version } = await fetchLatestBaileysVersion();

  const sock = makeWASocket({
    version,
    auth: state,
    logger: pino({ level: "silent" }),
    printQRInTerminal: false,
  });

  sockets.set(accountId, sock);

  // طلب كود الإقران (بديل الـ QR) لو الحساب لسه مش متسجل
  if (!state.creds.registered && phoneNumber) {
    try {
      await new Promise((r) => setTimeout(r, 1500)); // استنى الاتصال يبدأ
      const code = await sock.requestPairingCode(phoneNumber.replace(/[^0-9]/g, ""));
      onPairingCode(code);
    } catch (e) {
      onStatus(`⚠️ فشل طلب كود الإقران: ${e.message}`);
    }
  }

  sock.ev.on("creds.update", async () => {
    await saveCreds();
    await backupToMongo(accountId);
  });

  sock.ev.on("connection.update", async (update) => {
    const { connection, lastDisconnect } = update;
    if (connection === "open") {
      await upsertAccount(accountId, { connected: true, phoneNumber });
      await logEvent(accountId, "connected", {});
      onStatus(`✅ الحساب ${phoneNumber || accountId} اتصل بنجاح`);
    } else if (connection === "close") {
      const statusCode = lastDisconnect?.error?.output?.statusCode;
      await upsertAccount(accountId, { connected: false });
      await logEvent(accountId, "disconnected", { statusCode });

      if (statusCode === DisconnectReason.loggedOut) {
        onStatus(`🚫 الحساب ${phoneNumber || accountId} اتفصل نهائي (لوج آوت). لازم تربطه تاني.`);
        await removeAccount(accountId);
        sockets.delete(accountId);
      } else {
        onStatus(`⚠️ الحساب ${phoneNumber || accountId} انقطع، بيحاول يتصل تاني...`);
        setTimeout(() => {
          startAccount(accountId, phoneNumber, { onPairingCode, onNotify, onStatus }).catch(console.error);
        }, 4000);
      }
    }
  });

  // ===== استقبال رسائل جديدة =====
  sock.ev.on("messages.upsert", async ({ messages, type }) => {
    if (type !== "notify") return;
    const settings = await getSettings(accountId);

    for (const msg of messages) {
      if (!msg.message) continue;
      const jid = msg.key.remoteJid;
      if (jid === "status@broadcast") continue;

      const { type: msgType, text } = extractTextAndType(msg);
      const senderName = msg.pushName || jid.split("@")[0];
      const fromMe = msg.key.fromMe;

      rememberMessage(accountId, msg.key.id, { jid, type: msgType, text, senderName, fromMe });

      if (!typeAllowed(settings, msgType)) continue;

      let mediaBuffer = null;
      if (["image", "video", "document", "voice", "audio"].includes(msgType)) {
        try {
          mediaBuffer = await downloadMediaMessage(msg, "buffer", {});
        } catch (e) {
          // لو تحميل الميديا فشل، نبعت النص/الوصف بس من غير ميديا
        }
      }

      await logEvent(accountId, "received", { jid, msgType, fromMe });
      await onNotify({
        accountId,
        waMessageId: msg.key.id,
        jid,
        senderName,
        fromMe,
        type: msgType,
        text,
        mediaBuffer,
      });
    }
  });

  // ===== كشف الحذف والتعديل =====
  sock.ev.on("messages.update", async (updates) => {
    const settings = await getSettings(accountId);
    for (const { key, update } of updates) {
      const cached = cacheFor(accountId).get(key.id);

      // حذف (revoke) - بيليز بيبعت update.message = null أو protocolMessage نوعه REVOKE
      const isDeleted =
        update.message === null ||
        update?.messageStubType === 1 /* REVOKE */;

      if (isDeleted && settings.notifyDeleted && !settings.paused) {
        await logEvent(accountId, "deleted", { jid: cached?.jid, waMessageId: key.id });
        await onNotify({
          accountId,
          jid: cached?.jid || key.remoteJid,
          senderName: cached?.senderName || "مجهول",
          type: "deleted",
          text: cached ? `${cached.text || "(ميديا بدون نص)"}` : "(الرسالة الأصلية مش محفوظة عندنا)",
          originalType: cached?.type,
        });
      }

      // تعديل - بيجي فيه message محتوي editedMessage
      const editedMsg = update?.message?.editedMessage?.message || update?.message?.protocolMessage?.editedMessage;
      if (editedMsg && settings.notifyEdited && !settings.paused) {
        const newText =
          editedMsg.conversation || editedMsg.extendedTextMessage?.text || "(تعديل على محتوى غير نصي)";
        await logEvent(accountId, "edited", { jid: cached?.jid, waMessageId: key.id });
        await onNotify({
          accountId,
          jid: cached?.jid || key.remoteJid,
          senderName: cached?.senderName || "مجهول",
          type: "edited",
          text: `قبل التعديل: ${cached?.text || "غير معروف"}\nبعد التعديل: ${newText}`,
        });
        rememberMessage(accountId, key.id, { ...cached, text: newText });
      }
    }
  });

  return sock;
}

async function sendText(accountId, jid, text) {
  const sock = sockets.get(accountId);
  if (!sock) throw new Error("الحساب مش متصل دلوقتي");
  await sock.sendMessage(jid, { text });
}

function isConnected(accountId) {
  return sockets.has(accountId);
}

module.exports = { startAccount, sendText, isConnected };
