const { MongoClient } = require("mongodb");

let client, db;

async function connectDB(uri) {
  client = new MongoClient(uri);
  await client.connect();
  db = client.db("wa_bridge");
  // فهرس بسيط يسرّع البحث عن الحسابات
  await db.collection("accounts").createIndex({ accountId: 1 }, { unique: true });
  console.log("✅ اتصل بقاعدة البيانات بنجاح");
  return db;
}

function getDB() {
  if (!db) throw new Error("قاعدة البيانات لسه مش متصلة");
  return db;
}

// ===== تخزين ملفات جلسة بيليز (auth state) كـ backup في مونجو =====
async function saveAuthFolderToMongo(accountId, folderFiles) {
  await getDB().collection("sessions").updateOne(
    { accountId },
    { $set: { accountId, files: folderFiles, updatedAt: new Date() } },
    { upsert: true }
  );
}

async function loadAuthFolderFromMongo(accountId) {
  const doc = await getDB().collection("sessions").findOne({ accountId });
  return doc ? doc.files : null;
}

async function deleteAuthFolderFromMongo(accountId) {
  await getDB().collection("sessions").deleteOne({ accountId });
}

// ===== الحسابات المرتبطة (أرقام الواتساب) =====
async function listAccounts() {
  return getDB().collection("accounts").find({}).toArray();
}

async function upsertAccount(accountId, data) {
  await getDB().collection("accounts").updateOne(
    { accountId },
    { $set: { accountId, ...data, updatedAt: new Date() } },
    { upsert: true }
  );
}

async function removeAccount(accountId) {
  await getDB().collection("accounts").deleteOne({ accountId });
  await deleteAuthFolderFromMongo(accountId);
}

// ===== إعدادات الإشعارات لكل حساب =====
const DEFAULT_SETTINGS = {
  paused: false,
  notifyText: true,
  notifyMedia: true,
  notifyVoice: true,
  notifyEdited: true,
  notifyDeleted: true,
};

async function getSettings(accountId) {
  const doc = await getDB().collection("accounts").findOne({ accountId });
  return { ...DEFAULT_SETTINGS, ...(doc?.settings || {}) };
}

async function updateSettings(accountId, partial) {
  const current = await getSettings(accountId);
  const next = { ...current, ...partial };
  await getDB().collection("accounts").updateOne(
    { accountId },
    { $set: { settings: next } }
  );
  return next;
}

// ===== سجل الأحداث (رسمي فقط - بدون محاولة استرجاع محتوى محذوف) =====
async function logEvent(accountId, type, meta) {
  await getDB().collection("events").insertOne({
    accountId,
    type, // sent | received | deleted | edited | disconnected | connected
    meta,
    at: new Date(),
  });
}

// ===== ربط رسالة تيليجرام الموجّهة برسالة واتساب الأصلية (عشان الرد يشتغل) =====
async function mapTelegramMessageToWA(tgMessageId, waJid, accountId) {
  await getDB().collection("message_map").insertOne({
    tgMessageId,
    waJid,
    accountId,
    at: new Date(),
  });
}

async function getWAFromTelegramMessage(tgMessageId) {
  return getDB().collection("message_map").findOne({ tgMessageId });
}

module.exports = {
  connectDB,
  getDB,
  saveAuthFolderToMongo,
  loadAuthFolderFromMongo,
  deleteAuthFolderFromMongo,
  listAccounts,
  upsertAccount,
  removeAccount,
  getSettings,
  updateSettings,
  logEvent,
  mapTelegramMessageToWA,
  getWAFromTelegramMessage,
};
