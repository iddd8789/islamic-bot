# -*- coding: utf-8 -*-
"""Render free-tier wrapper (additive only; bot.py is untouched).
1) restores bot.db from a PRIVATE GitHub repo, 2) health server + self-ping so
Render does not sleep, 3) backs bot.db up every few minutes, 4) runs bot.py."""
import os, sys, time, sqlite3, hashlib, shutil, threading, subprocess, runpy, logging
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.request import urlopen

log = logging.getLogger("wrapper"); logging.basicConfig(level=logging.INFO, format="%(asctime)s wrapper %(message)s")
DB = os.environ.setdefault("DB_PATH", "/tmp/bot.db")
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

def backup():
    global last_hash
    if not os.path.exists(DB) or not os.path.isdir(WD): return
    tmp = os.path.join(WD, "bot.db.tmp")
    src = sqlite3.connect(DB); dst = sqlite3.connect(tmp); src.backup(dst); dst.close(); src.close()
    h = hashlib.sha256(open(tmp, "rb").read()).hexdigest()
    if h == last_hash: os.remove(tmp); return
    os.replace(tmp, os.path.join(WD, "bot.db"))
    sh("git", "-C", WD, "add", "bot.db")
    sh("git", "-C", WD, "commit", "--amend", "-m", "backup", "--allow-empty") if sh("git", "-C", WD, "rev-parse", "HEAD").returncode == 0 else sh("git", "-C", WD, "commit", "-m", "backup")
    r = sh("git", "-C", WD, "push", "-f", "origin", "HEAD:main")
    if r.returncode == 0: last_hash = h; log.info("backup pushed")
    else: log.info("backup push failed: %s", r.stderr[-300:])

def backup_loop():
    while True:
        time.sleep(300)
        try: backup()
        except Exception as e: log.info("backup error: %s", e)

class H(BaseHTTPRequestHandler):
    def do_GET(self): self.send_response(200); self.end_headers(); self.wfile.write(b"ok")
    do_HEAD = do_GET
    def log_message(self, *a): pass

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
    srv = HTTPServer(("0.0.0.0", int(os.environ.get("PORT", "10000"))), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    threading.Thread(target=ping_loop, daemon=True).start()
    if git_ok: threading.Thread(target=backup_loop, daemon=True).start()
    here = os.path.dirname(os.path.abspath(__file__)); sys.path.insert(0, here)
    try:
        runpy.run_path(os.path.join(here, "bot.py"), run_name="__main__")
    finally:
        if git_ok:
            try: backup()
            except Exception as e: log.info("final backup error: %s", e)
