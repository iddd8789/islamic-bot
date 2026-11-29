const fs = require("fs");
const path = require("path");
const {
  saveAuthFolderToMongo,
  loadAuthFolderFromMongo,
} = require("./db");

const SESSIONS_ROOT = path.join(__dirname, "..", "sessions_local");

function folderFor(accountId) {
  return path.join(SESSIONS_ROOT, accountId);
}

// قبل ما نبدأ بيليز: لو فيه نسخة محفوظة في مونجو ومفيش مجلد محلي، نرجّعها
async function restoreIfNeeded(accountId) {
  const dir = folderFor(accountId);
  if (fs.existsSync(dir) && fs.readdirSync(dir).length > 0) return; // موجودة أصلاً محليًا

  const files = await loadAuthFolderFromMongo(accountId);
  if (!files) return; // أول مرة، مفيش حاجة نرجعها

  fs.mkdirSync(dir, { recursive: true });
  for (const [name, base64Content] of Object.entries(files)) {
    fs.writeFileSync(path.join(dir, name), Buffer.from(base64Content, "base64"));
  }
  console.log(`🔄 رجّعت جلسة الحساب ${accountId} من قاعدة البيانات`);
}

// بعد كل تحديث لبيانات الاعتماد: نرفع نسخة محدثة على مونجو
async function backupToMongo(accountId) {
  const dir = folderFor(accountId);
  if (!fs.existsSync(dir)) return;

  const files = {};
  for (const name of fs.readdirSync(dir)) {
    const content = fs.readFileSync(path.join(dir, name));
    files[name] = content.toString("base64");
  }
  await saveAuthFolderToMongo(accountId, files);
}

function localAuthPath(accountId) {
  const dir = folderFor(accountId);
  fs.mkdirSync(dir, { recursive: true });
  return dir;
}

module.exports = { restoreIfNeeded, backupToMongo, localAuthPath };
