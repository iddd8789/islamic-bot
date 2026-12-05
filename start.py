# -*- coding: utf-8 -*-
"""Render free-tier wrapper (additive only; bot.py is untouched).
1) restores bot.db from a PRIVATE GitHub repo, 2) health server + self-ping so
Render does not sleep, 3) backs bot.db up every few minutes, 4) runs bot.py."""
import os, sys, time, sqlite3, hashlib, shutil, threading, subprocess, runpy, logging, json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.request import urlopen

log = logging.getLogger("wrapper"); logging.basicConfig(level=logging.INFO, format="%(asctime)s wrapper %(message)s")
logging.getLogger("httpx").setLevel(logging.WARNING)  # keep bot tokens out of request logs
DB = os.environ.setdefault("DB_PATH", "/tmp/bot.db")
DB2 = os.environ.setdefault("TASKS_DB_PATH", "/tmp/tasks.db")
GAME_JSON = os.environ.setdefault("GAME_JSON_PATH", "/tmp/game_data.json")
REPO = os.environ.get("BACKUP_REPO", "")          # e.g. git@github.com:iddd8789/islamic-bot-data.git
KEY = os.environ.get("BACKUP_SSH_KEY", "")
WD = "/tmp/data"; last_hash = None

def sh(*a, **k): return subprocess.run(a, capture_output=True, text=True, timeout=120, **k)

def setup_git():
    if not (REPO and KEY): return False
    os.makedirs(os.path.expanduser("~/.ssh"), exist_ok=True)
    kp = os.path.expanduser("~/.ssh/backup_key")
    open(kp, "w").write(KEY.replace("\\n", "\n").strip() + "\n"); os.chmod(kp, 0o600)
    os.environ["GIT_SSH_COMMAND"] = f"ssh -i {kp} -o StrictHostKeyChecking=accept-new -o IdentitiesOnly=yes"
    return True

def restore():
    shutil.rmtree(WD, ignore_errors=True)
    r = sh("git", "clone", "--depth", "1", REPO, WD)
    if r.returncode: log.info("clone failed: %s", r.stderr[-300:]); return
    sh("git", "-C", WD, "config", "user.email", "bot@local"); sh("git", "-C", WD, "config", "user.name", "bot")
    src = os.path.join(WD, "bot.db")
    if os.path.exists(src) and not os.path.exists(DB):
        shutil.copy(src, DB); log.info("restored bot.db (%d bytes)", os.path.getsize(DB))
    else: log.info("no backup to restore (fresh start)")
    src2 = os.path.join(WD, "tasks.db")
    if os.path.exists(src2) and not os.path.exists(DB2):
        shutil.copy(src2, DB2); log.info("restored tasks.db (%d bytes)", os.path.getsize(src2))
    src3 = os.path.join(WD, "game_data.json")
    if os.path.exists(src3) and not os.path.exists(GAME_JSON):
        shutil.copy(src3, GAME_JSON); log.info("restored game_data.json")

def backup():
    global last_hash
    if not os.path.isdir(WD): return
    if not (os.path.exists(DB) or os.path.exists(DB2)): return
    added, hsh = [], hashlib.sha256()
    for dbp, name in ((DB, "bot.db"), (DB2, "tasks.db")):
        if not os.path.exists(dbp): continue
        tmp = os.path.join(WD, name + ".tmp")
        src = sqlite3.connect(dbp); dst = sqlite3.connect(tmp); src.backup(dst); dst.close(); src.close()
        hsh.update(open(tmp, "rb").read())
        os.replace(tmp, os.path.join(WD, name)); added.append(name)
    if os.path.exists(GAME_JSON):
        tmp = os.path.join(WD, "game_data.json.tmp")
        shutil.copy(GAME_JSON, tmp)
        hsh.update(open(tmp, "rb").read())
        os.replace(tmp, os.path.join(WD, "game_data.json")); added.append("game_data.json")
    h = hsh.hexdigest()
    if h == last_hash: return
    sh("git", "-C", WD, "add", *added)
    sh("git", "-C", WD, "commit", "--amend", "-m", "backup", "--allow-empty") if sh("git", "-C", WD, "rev-parse", "HEAD").returncode == 0 else sh("git", "-C", WD, "commit", "-m", "backup")
    r = sh("git", "-C", WD, "push", "-f", "origin", "HEAD:main")
    if r.returncode == 0: last_hash = h; log.info("backup pushed")
    else: log.info("backup push failed: %s", r.stderr[-300:])

def backup_loop():
    while True:
        time.sleep(300)
        try: backup()
        except Exception as e: log.info("backup error: %s", e)

SELFTEST_URLS = {
    "v1": "https://www.tiktok.com/@jimmycarr/video/7466171907583364384",
    "v2": "https://www.tiktok.com/@kenanthompson/video/7358651218740137259",
}

PROBE_URL = "https://www.tiktok.com/@jimmycarr/video/7466171907583364384"

def _probe():
    """يجرب كل طرق الوصول لتيك توك من IP السيرفر ويرجع النتيجة لكل طريقة."""
    import urllib.request, urllib.parse
    from urllib.error import HTTPError
    full = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "en-US,en;q=0.9",
        "Referer": "https://www.tikwm.com/",
        "Origin": "https://www.tikwm.com",
        "sec-ch-ua": '"Chromium";v="131", "Not_A Brand";v="24"',
        "sec-ch-ua-mobile": "?0",
        "sec-ch-ua-platform": '"Windows"',
        "sec-fetch-dest": "empty", "sec-fetch-mode": "cors", "sec-fetch-site": "same-origin",
    }
    minimal = {"User-Agent": full["User-Agent"], "Referer": "https://www.tikwm.com/"}
    q = urllib.parse.quote(PROBE_URL, safe="")
    tik = "https://www.tikwm.com/api/?url=%s&hd=1" % q
    tests = {
        "tikwm_full": (tik, full, None),
        "tikwm_min": (tik, minimal, None),
        "tikwm_post": ("https://www.tikwm.com/api/", full, urllib.parse.urlencode({"url": PROBE_URL, "hd": "1"}).encode()),
        "allorigins": ("https://api.allorigins.win/raw?url=%s" % urllib.parse.quote(tik, safe=""), {"User-Agent": full["User-Agent"]}, None),
        "corsproxy": ("https://corsproxy.io/?%s" % urllib.parse.quote(tik, safe=""), {"User-Agent": full["User-Agent"]}, None),
        "jina": ("https://r.jina.ai/%s" % tik, {"User-Agent": full["User-Agent"]}, None),
    }
    out = {}
    for name, (url, hdrs, data) in tests.items():
        t0 = time.time()
        try:
            r = urllib.request.urlopen(urllib.request.Request(url, headers=hdrs, data=data), timeout=40)
            body = r.read()
            ok = b'"code":0' in body or b'"code": 0' in body
            out[name] = {"http": r.status, "ok": ok, "secs": round(time.time() - t0, 1), "head": body[:120].decode("utf-8", "replace")}
        except HTTPError as e:
            out[name] = {"http": e.code, "ok": False, "secs": round(time.time() - t0, 1), "head": e.read()[:120].decode("utf-8", "replace")}
        except Exception as e:
            out[name] = {"err": str(e)[:150], "secs": round(time.time() - t0, 1)}
    return out

def _selftest(which="v1"):
    """تشخيص: يجرب تحميل فيديو تيك توك من IP السيرفر ويرجع النتيجة."""
    import tempfile, json as _json
    out = {}
    url = SELFTEST_URLS.get(which, SELFTEST_URLS["v1"])
    wd = tempfile.mkdtemp(prefix="selftest_")
    try:
        import tiktok_bot as tb
        t0 = time.time()
        r = tb.prepare_video(url, wd)
        out["video"] = {"ok": True, "bytes": os.path.getsize(r["path"]), "title": (r.get("title") or "")[:80], "secs": round(time.time() - t0, 1)}
        t0 = time.time()
        a = tb.prepare_audio(url, wd)
        out["audio"] = {"ok": True, "bytes": os.path.getsize(a["path"]), "secs": round(time.time() - t0, 1)}
    except Exception as e:
        out["error"] = str(e)[:300]
    finally:
        shutil.rmtree(wd, ignore_errors=True)
    return out

class H(BaseHTTPRequestHandler):
    def do_GET(self):
        try:
            if self.path.startswith("/selftest"):
                key = os.environ.get("SELFTEST_KEY", "")
                from urllib.parse import urlparse, parse_qs
                q = parse_qs(urlparse(self.path).query)
                if not key or q.get("k", [""])[0] != key:
                    self.send_response(404); self.end_headers(); self.wfile.write(b"nope"); return
                w = q.get("which", ["v1"])[0]
                body = json.dumps(_probe() if w == "probe" else _selftest(w)).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers(); self.wfile.write(body); return
        except Exception as e:
            log.info("selftest error: %s", e)
        self.send_response(200); self.end_headers(); self.wfile.write(b"ok")
    do_HEAD = do_GET
    def log_message(self, *a): pass

def _child_supervisor(env_name, script_name, label):
    tok = os.environ.get(env_name, "").strip()
    if not tok:
        log.info("%s not set: %s bot disabled", env_name, label)
        return
    script = os.path.join(os.path.dirname(os.path.abspath(__file__)), script_name)
    while True:
        try:
            p = subprocess.Popen([sys.executable, "-u", script])
            log.info("%s bot started pid=%s", label, p.pid)
            p.wait()
            log.info("%s bot exited rc=%s, restarting in 10s", label, p.returncode)
        except Exception as e:
            log.info("%s bot spawn error: %s", label, e)
        time.sleep(10)

def tiktok_supervisor():
    _child_supervisor("TIKTOK_BOT_TOKEN", "tiktok_bot.py", "tiktok")

def tasks_supervisor():
    _child_supervisor("TASKS_BOT_TOKEN", "tasks_bot.py", "tasks")

def game_supervisor():
    tok = os.environ.get("GAME_BOT_TOKEN", "").strip()
    oid = os.environ.get("GAME_OWNER_ID", "").strip()
    if not tok or not oid:
        log.info("GAME_BOT_TOKEN/GAME_OWNER_ID not set: game bot disabled")
        return
    script = os.path.join(os.path.dirname(os.path.abspath(__file__)), "game", "bot.py")
    env = dict(os.environ)
    env["BOT_TOKEN"] = tok
    env["OWNER_ID"] = oid
    while True:
        try:
            p = subprocess.Popen([sys.executable, "-u", script], env=env, cwd="/tmp")
            log.info("game bot started pid=%s", p.pid)
            p.wait()
            log.info("game bot exited rc=%s, restarting in 10s", p.returncode)
        except Exception as e:
            log.info("game bot spawn error: %s", e)
        time.sleep(10)

def ping_loop():
    url = os.environ.get("RENDER_EXTERNAL_URL")
    while url:
        time.sleep(300)
        try: urlopen(url, timeout=20).read()
        except Exception: pass

if __name__ == "__main__":
    git_ok = setup_git()
    if git_ok: restore()
    else: log.info("BACKUP_REPO/BACKUP_SSH_KEY not set: no persistence")
    srv = ThreadingHTTPServer(("0.0.0.0", int(os.environ.get("PORT", "10000"))), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    threading.Thread(target=ping_loop, daemon=True).start()
    if git_ok: threading.Thread(target=backup_loop, daemon=True).start()
    threading.Thread(target=tiktok_supervisor, daemon=True).start()
    threading.Thread(target=tasks_supervisor, daemon=True).start()
    threading.Thread(target=game_supervisor, daemon=True).start()
    here = os.path.dirname(os.path.abspath(__file__)); sys.path.insert(0, here)
    try:
        runpy.run_path(os.path.join(here, "bot.py"), run_name="__main__")
    finally:
        if git_ok:
            try: backup()
            except Exception as e: log.info("final backup error: %s", e)
