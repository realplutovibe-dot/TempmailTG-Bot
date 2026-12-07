# -*- coding: utf-8 -*-
"""
hosting.py  --  everything the bot needs to live happily on Render (free tier)
===============================================================================

1. Tiny web server   : answers GET/HEAD on $PORT so Render sees a "web service".
2. Keep-alive pinger : hits the service's own public URL every few minutes so
                       Render's 15-minute idle spin-down never kicks in.
3. GitHub backup     : the SQLite DB is copied to a (private!) GitHub repo
                       whenever it changes -- in a BACKGROUND THREAD, so the
                       bot never stalls -- and restored automatically on boot
                       when Render has wiped the disk.

Only needs `requests` + the standard library.

Environment variables
---------------------
GITHUB_TOKEN     fine-grained PAT, "Contents: Read and write" on the data repo
GITHUB_REPO      "owner/repo"  (use a PRIVATE repo -- the DB holds mailbox tokens)
GITHUB_BRANCH    default "main"
GITHUB_DB_PATH   default "data/tempmail_bot.db"
BACKUP_INTERVAL  seconds to batch changes before a push (default 180, min 30)
PORT             set by Render (default 10000)
KEEPALIVE_URL    optional; defaults to RENDER_EXTERNAL_URL (set by Render)
PING_INTERVAL    seconds between self-pings (default 300)
"""
import base64
import hashlib
import http.server
import os
import sqlite3
import sys
import tempfile
import threading
import time
import urllib.parse
from datetime import datetime, timezone

import requests


def _int_env(name, default, minimum=None):
    try:
        v = int(os.getenv(name) or default)
    except ValueError:
        v = default
    return max(minimum, v) if minimum is not None else v


# ----------------------------------------------------------------------------
#  config (read once at import)
# ----------------------------------------------------------------------------
GITHUB_API = (os.getenv("GITHUB_API_URL") or "https://api.github.com").rstrip("/")
GH_TOKEN = (os.getenv("GITHUB_TOKEN") or "").strip()
GH_REPO = (os.getenv("GITHUB_REPO") or "").strip().strip("/")
GH_BRANCH = (os.getenv("GITHUB_BRANCH") or "main").strip()
GH_PATH = (os.getenv("GITHUB_DB_PATH") or "data/tempmail_bot.db").strip().lstrip("/")
BACKUP_INTERVAL = _int_env("BACKUP_INTERVAL", 180, 30)
PING_INTERVAL = _int_env("PING_INTERVAL", 300, 30)
MAX_BYTES = 90 * 1024 * 1024          # GitHub Contents API hard limit is 100 MB

ENABLED = bool(GH_TOKEN and GH_REPO)

_db_path = None
_dirty = threading.Event()
_lock = threading.Lock()              # only one upload at a time
_state = {
    "sha": None,          # sha of the file currently on GitHub
    "last_hash": None,    # sha256 of the last uploaded snapshot
    "last_ok": None,      # datetime of last successful push
    "last_msg": "not run yet",
    "pushes": 0,
    "disabled": None,     # reason string if backups got switched off
}


def _log(msg):
    print(f"[hosting] {msg}", flush=True)


def configure(db_path):
    """Tell the module where the SQLite file lives."""
    global _db_path
    _db_path = db_path


def is_active():
    return ENABLED and not _state["disabled"]


def mark_dirty():
    """Called by the bot after every DB write. Cheap + thread-safe."""
    if is_active():
        _dirty.set()


def status_text():
    if not ENABLED:
        return "off (GITHUB_TOKEN / GITHUB_REPO not set)"
    if _state["disabled"]:
        return "disabled: " + _state["disabled"]
    when = _state["last_ok"].strftime("%Y-%m-%d %H:%M:%S UTC") if _state["last_ok"] else "never"
    return f"on -> {GH_REPO}:{GH_PATH} | last ok: {when} | pushes: {_state['pushes']}"


# ----------------------------------------------------------------------------
#  1. health web server
# ----------------------------------------------------------------------------
class _Health(http.server.BaseHTTPRequestHandler):
    server_version = "tempmail-bot"

    def _reply(self, head_only=False):
        body = b'{"status":"ok"}'
        try:
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if not head_only:
                self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_GET(self):
        self._reply()

    def do_HEAD(self):
        self._reply(head_only=True)

    def log_message(self, *args):     # keep Render logs clean
        pass


def start_web_server(port=None):
    port = int(port if port is not None else (os.getenv("PORT") or 10000))
    srv = http.server.ThreadingHTTPServer(("0.0.0.0", port), _Health)
    threading.Thread(target=srv.serve_forever, daemon=True, name="web").start()
    _log(f"health server listening on 0.0.0.0:{port}")
    return srv


# ----------------------------------------------------------------------------
#  2. keep-alive pinger
# ----------------------------------------------------------------------------
def _keepalive_loop(url):
    _log(f"keep-alive pinging {url} every {PING_INTERVAL}s")
    time.sleep(45)                     # let the server finish booting first
    while True:
        try:
            requests.get(url, timeout=30)
        except Exception as e:
            _log(f"ping failed (will retry): {e}")
        time.sleep(PING_INTERVAL)


# ----------------------------------------------------------------------------
#  3. GitHub backup / restore
# ----------------------------------------------------------------------------
def _headers(raw=False):
    return {
        "Authorization": f"Bearer {GH_TOKEN}",
        "Accept": "application/vnd.github.raw+json" if raw else "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "tempmail-bot-backup",
    }


def _file_url():
    return f"{GITHUB_API}/repos/{GH_REPO}/contents/{urllib.parse.quote(GH_PATH, safe='/')}"


def _check_repo():
    """'ok' | 'denied' (bad token/repo name -> misconfig) | 'transient'."""
    try:
        r = requests.get(f"{GITHUB_API}/repos/{GH_REPO}", headers=_headers(), timeout=30)
    except Exception as e:
        _log(f"cannot reach GitHub: {e}")
        return "transient"
    if r.status_code == 200:
        return "ok"
    if r.status_code in (401, 403, 404) and "rate limit" not in r.text.lower():
        _log(f"repo check -> HTTP {r.status_code}: {r.text[:160]}")
        return "denied"
    _log(f"repo check -> HTTP {r.status_code}")
    return "transient"


def _remote_sha():
    """sha of the backup file on GitHub, or None if it does not exist yet."""
    r = requests.get(_file_url(), headers=_headers(), params={"ref": GH_BRANCH}, timeout=30)
    if r.status_code == 404:
        return None
    r.raise_for_status()
    js = r.json()
    return js.get("sha") if isinstance(js, dict) else None


def _snapshot(dst):
    """Consistent copy of the live DB (safe while the bot is writing to it)."""
    src = sqlite3.connect(_db_path, timeout=30)
    try:
        out = sqlite3.connect(dst)
        try:
            src.backup(out)
        finally:
            out.close()
    finally:
        src.close()


def _put(content_b64, message, sha):
    payload = {"message": message, "content": content_b64, "branch": GH_BRANCH}
    if sha:
        payload["sha"] = sha
    return requests.put(_file_url(), headers=_headers(), json=payload, timeout=180)


def backup_now(reason="auto", force=False):
    """Blocking. Returns (ok: bool, message: str). Run it in a thread."""
    if not ENABLED:
        return False, "GitHub backup is not configured."
    if _state["disabled"]:
        return False, "Backup disabled: " + _state["disabled"]
    if not _db_path or not os.path.exists(_db_path):
        return False, "No database file yet."

    with _lock:
        fd, tmp = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        try:
            _snapshot(tmp)
            with open(tmp, "rb") as fh:
                data = fh.read()
            if len(data) > MAX_BYTES:
                msg = f"DB is {len(data)//1048576} MB -- too big for the GitHub contents API."
                _state["last_msg"] = msg
                return False, msg

            digest = hashlib.sha256(data).hexdigest()
            if not force and digest == _state["last_hash"]:
                return True, "unchanged"

            b64 = base64.b64encode(data).decode()
            stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
            message = f"backup {stamp} ({reason})"

            sha = _state["sha"] or _remote_sha()
            r = _put(b64, message, sha)
            if r.status_code in (409, 422):          # stale / missing sha -> refresh once
                sha = _remote_sha()
                r = _put(b64, message, sha)

            if r.status_code in (200, 201):
                _state["sha"] = r.json()["content"]["sha"]
                _state["last_hash"] = digest
                _state["last_ok"] = datetime.now(timezone.utc)
                _state["pushes"] += 1
                _state["last_msg"] = "ok"
                return True, f"pushed {len(data)//1024} KB"
            msg = f"GitHub HTTP {r.status_code}: {r.text[:200]}"
            _state["last_msg"] = msg
            return False, msg
        except Exception as e:
            _state["last_msg"] = repr(e)
            return False, repr(e)
        finally:
            try:
                os.remove(tmp)
            except OSError:
                pass


def _backup_loop():
    _log(f"backup worker started (batches changes for {BACKUP_INTERVAL}s)")
    while True:
        _dirty.wait()
        time.sleep(BACKUP_INTERVAL)        # let more writes pile into one push
        _dirty.clear()
        ok, msg = backup_now("auto")
        if ok:
            if msg != "unchanged":
                _log(f"backup {msg}")
        else:
            _log(f"backup failed, will retry: {msg}")
            _dirty.set()


def restore_on_boot():
    """Call BEFORE the bot touches the DB.  Restores from GitHub if the disk is empty."""
    if not ENABLED:
        _log("GitHub backup OFF -- set GITHUB_TOKEN + GITHUB_REPO or data is lost on restart.")
        return
    if not _db_path:
        raise RuntimeError("hosting.configure(db_path) must be called first")

    verdict = "transient"
    for attempt in range(1, 6):
        verdict = _check_repo()
        if verdict != "transient":
            break
        time.sleep(4 * attempt)
    if verdict == "denied":
        _state["disabled"] = "GitHub says no -- check GITHUB_TOKEN permissions and GITHUB_REPO name"
        _log("!" * 60)
        _log("BACKUP DISABLED: " + _state["disabled"])
        _log("!" * 60)
        return
    if verdict == "transient":
        sys.exit("[hosting] GitHub unreachable -- exiting (safer than starting with an "
                 "empty DB that could later overwrite your backup). Render will restart me.")

    if os.path.exists(_db_path) and os.path.getsize(_db_path) > 0:
        _log("local DB found -- keeping it (no restore needed)")
        return

    last_err = "unknown"
    for attempt in range(1, 6):
        try:
            r = requests.get(_file_url(), headers=_headers(raw=True),
                             params={"ref": GH_BRANCH}, timeout=120)
            if r.status_code == 404:
                _log("no backup on GitHub yet -- fresh start, first backup will be created")
                _dirty.set()
                return
            if r.status_code == 200:
                tmp = _db_path + ".restore"
                with open(tmp, "wb") as fh:
                    fh.write(r.content)
                conn = sqlite3.connect(tmp)
                try:
                    names = {x[0] for x in conn.execute(
                        "SELECT name FROM sqlite_master WHERE type='table'")}
                finally:
                    conn.close()
                if "users" not in names:
                    os.remove(tmp)
                    sys.exit("[hosting] backup on GitHub is not a valid bot DB -- refusing to continue.")
                os.replace(tmp, _db_path)
                _log(f"restored DB from GitHub ({len(r.content)//1024} KB)")
                return
            last_err = f"HTTP {r.status_code}"
        except SystemExit:
            raise
        except Exception as e:
            last_err = repr(e)
        _log(f"restore attempt {attempt}/5 failed: {last_err}")
        time.sleep(5 * attempt)
    sys.exit(f"[hosting] could not download backup ({last_err}) -- exiting to protect it.")


# ----------------------------------------------------------------------------
#  start everything
# ----------------------------------------------------------------------------
def start_background_workers():
    if is_active():
        threading.Thread(target=_backup_loop, daemon=True, name="gh-backup").start()
    url = (os.getenv("KEEPALIVE_URL") or os.getenv("RENDER_EXTERNAL_URL") or "").strip()
    if url:
        threading.Thread(target=_keepalive_loop, args=(url,), daemon=True, name="keepalive").start()
    else:
        _log("keep-alive OFF (no RENDER_EXTERNAL_URL / KEEPALIVE_URL) -- fine for local runs")
