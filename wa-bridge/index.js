require("dotenv").config();
const { connectDB, listAccounts } = require("./src/db");
const { initBot, deliverNotification } = require("./src/telegramBot");
const { startAccount } = require("./src/waAccount");

async function main() {
  const { TELEGRAM_BOT_TOKEN, OWNER_TELEGRAM_ID, MONGODB_URI } = process.env;

  if (!TELEGRAM_BOT_TOKEN || !OWNER_TELEGRAM_ID || !MONGODB_URI) {
    console.error("❌ لازم تظبط TELEGRAM_BOT_TOKEN و OWNER_TELEGRAM_ID و MONGODB_URI في ملف .env");
    process.exit(1);
  }

  await connectDB(MONGODB_URI);

  const bot = initBot({ token: TELEGRAM_BOT_TOKEN, ownerId: OWNER_TELEGRAM_ID });
  console.log("🤖 بوت تيليجرام شغال");

  // إعادة ربط أي حسابات واتساب كانت متصلة قبل كده (بعد ريستارت السيرفر مثلاً)
  const accounts = await listAccounts();
  for (const acc of accounts) {
    console.log(`🔄 بحاول أرجّع حساب ${acc.phoneNumber || acc.accountId}...`);
    startAccount(acc.accountId, acc.phoneNumber, {
      onPairingCode: () => {}, // مش هيتحتاج لو الجلسة محفوظة أصلاً
      onNotify: (payload) => deliverNotification(bot, OWNER_TELEGRAM_ID, payload).catch((e) => console.error(e)),
      onStatus: (text) => bot.sendMessage(OWNER_TELEGRAM_ID, text).catch(() => {}),
    }).catch((e) => console.error(`فشل إرجاع الحساب ${acc.accountId}:`, e.message));
  }
}

main().catch((e) => {
  console.error("خطأ فادح:", e);
  process.exit(1);
});
