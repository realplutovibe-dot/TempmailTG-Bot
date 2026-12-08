#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
TEMP MAIL BOT  --  RENDER-READY SINGLE APP
==========================================
Providers + rich messages + bot + MTProto runner in one file, plus hosting.py
(health server, keep-alive pinger, automatic GitHub backup/restore).

Run locally:
    pip install -r requirements.txt
    BOT_TOKEN=xxxx python3 app.py

Required env vars:
    BOT_TOKEN         bot token from @BotFather            (REQUIRED)

Recommended env vars:
    ADMIN_IDS         comma-separated Telegram user IDs   
    TG_API_ID/TG_API_HASH   your own pair from my.telegram.org (defaults to a public pair)
    GITHUB_TOKEN, GITHUB_REPO   private repo used to back up the database
    BOT_USERNAME      only if you want to override the auto-detected username
    OPEN_ACCESS       1 = everybody may use the bot (default), 0 = allow-list only
    BANNER_VIDEO      banner video path (default banner.mp4, optional)
See README.md for the full list.
"""


import os as _os
import sys as _sys

# ── AUTO-INSTALL GUARD ─────────────────────────────────────────────────────
# Render already runs `pip install -r requirements.txt` at build time. This is
# only a safety net: if a package is somehow missing at runtime, install it now.
def _ensure_deps():
    if _os.getenv("SKIP_AUTO_INSTALL"):
        return
    import importlib.util as _iu
    import subprocess as _sp
    need = {"telethon": "telethon>=1.43",
            "telegram": "python-telegram-bot>=21.0,<23",
            "requests": "requests"}
    missing = []
    for mod, pkg in need.items():
        try:
            found = _iu.find_spec(mod) is not None
        except (ImportError, ValueError):
            found = False
        if not found:
            missing.append(pkg)
    if missing:
        print("[boot] installing missing packages:", missing, flush=True)
        _sp.check_call([_sys.executable, "-m", "pip", "install", "--quiet", *missing])


_ensure_deps()

# ── SECRETS COME FROM ENVIRONMENT VARIABLES ONLY ───────────────────────────
# Never hard-code the token in this file (it ends up on GitHub).
if not _os.getenv("BOT_TOKEN"):
    _sys.exit("[FATAL] BOT_TOKEN environment variable is missing. "
              "Set it in Render -> Environment (token from @BotFather).")
_os.environ.setdefault("OPEN_ACCESS", "1")

import hosting   # health web server + keep-alive + GitHub backup (hosting.py)




# ==========================================================================
#  SECTION 1 / 4  --  MAIL PROVIDERS
# ==========================================================================

"""
Multi-provider temporary email layer for tempmail_bot.py
=========================================================
Free, no-API-key providers that were live-tested:

  * tempmailio   -> api.internal.temp-mail.io   (7 domains, custom names)
  * mailtm       -> api.mail.tm                 (1 domain, custom names)
  * inboxes      -> inboxes.com/api/v2          (18 domains, custom names)
  * maildrop     -> api.maildrop.cc/graphql     (1 domain, custom names)
  * guerrilla    -> api.guerrillamail.com       (1 domain, custom names)

Every provider is normalised to the same shape so the bot does not care
which backend a mailbox lives on.
"""

import json
import random
import re
import string
import time
from datetime import datetime, timezone, timedelta

import requests

TIMEOUT = 20
UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"


class ProviderError(Exception):
    """Any provider-side failure with a user-friendly message."""


class RateLimited(ProviderError):
    """Provider answered 429 / asked us to slow down."""


# ---------------------------------------------------------------------------
#  tiny HTTP helpers
# ---------------------------------------------------------------------------

def _req(method, url, *, retries=2, **kw):
    kw.setdefault("timeout", TIMEOUT)
    kw.setdefault("headers", {})
    kw["headers"].setdefault("User-Agent", UA)
    last = None
    for attempt in range(retries):
        try:
            r = requests.request(method, url, **kw)
            if r.status_code == 429:
                if attempt == retries - 1:
                    raise RateLimited("Provider rate-limit (429). Thodi der baad try karein.")
                time.sleep(min(float(r.headers.get("Retry-After") or 0) or 2 * (attempt + 1), 10))
                continue
            return r
        except RateLimited:
            raise
        except Exception as e:  # network / timeout
            last = e
            if attempt == retries - 1:
                break
            time.sleep(1.2 * (attempt + 1))
    raise ProviderError(f"Network issue: {last}")


def _rand(n=10):
    return "".join(random.choices(string.ascii_lowercase + string.digits, k=n))


def _clean_name(name):
    if not name:
        return ""
    name = name.strip().lower()
    if "@" in name:
        name = name.split("@", 1)[0]
    return re.sub(r"[^a-z0-9._-]", "", name)


IST = timezone(timedelta(hours=5, minutes=30))


def now_ist() -> str:
    """Current timestamp formatted in Indian Standard Time (IST, UTC+5:30)."""
    return datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S")


def to_ist(val) -> str:
    """Convert Unix timestamps or ISO-8601/UTC strings into IST (YYYY-MM-DD HH:MM:SS)."""
    if not val:
        return now_ist()
    s = str(val).strip()
    try:
        if s.isdigit():
            return datetime.fromtimestamp(int(s), tz=IST).strftime("%Y-%m-%d %H:%M:%S")
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(IST).strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S"):
            try:
                dt = datetime.strptime(s[:19], fmt).replace(tzinfo=timezone.utc)
                return dt.astimezone(IST).strftime("%Y-%m-%d %H:%M:%S")
            except Exception:
                continue
        return s


def _iso(ts):
    try:
        return datetime.fromtimestamp(int(ts), tz=IST).strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        return now_ist()


# ---------------------------------------------------------------------------
#  domain cache
# ---------------------------------------------------------------------------
_DOMAIN_CACHE = {}          # provider -> (timestamp, [domains])
_DOMAIN_TTL = 3600


def _cached(provider, fetcher):
    now = time.time()
    hit = _DOMAIN_CACHE.get(provider)
    if hit and now - hit[0] < _DOMAIN_TTL and hit[1]:
        return hit[1]
    try:
        doms = fetcher()
        if doms:
            _DOMAIN_CACHE[provider] = (now, doms)
            return doms
    except Exception as e:
        print(f"[domains] {provider} failed: {e}")
    return hit[1] if hit else []


# ---------------------------------------------------------------------------
#  PROVIDER: tempmail.io  (7 domains, custom names)
# ---------------------------------------------------------------------------
TMIO_BASE = "https://api.internal.temp-mail.io/api/v3"


BLOCKED_DOMAINS = {"olipii.com"}


def _tmio_domains():
    r = _req("GET", f"{TMIO_BASE}/domains")
    if r.status_code == 200:
        return [
            d["name"]
            for d in r.json().get("domains", [])
            if d.get("name") and d["name"].strip().lower() not in BLOCKED_DOMAINS
        ]
    return []


def _tmio_create(name, domain):
    payload = {}
    if name:
        payload["name"] = name
    if domain:
        payload["domain"] = domain
    r = _req("POST", f"{TMIO_BASE}/email/new", json=payload)
    if r.status_code not in (200, 201):
        raise ProviderError(f"temp-mail.io error (HTTP {r.status_code}).")
    data = r.json()
    email = data.get("email")
    if not email:
        raise ProviderError("temp-mail.io ne email nahi di.")
    return {
        "email": email,
        "provider": "tempmailio",
        "token": data.get("token", ""),
        "password": "",
        "meta": {},
    }


def _tmio_messages(mb):
    r = _req("GET", f"{TMIO_BASE}/email/{mb['email']}/messages")
    if r.status_code != 200:
        return []
    out = []
    for m in r.json() or []:
        frm = m.get("from")
        if isinstance(frm, dict):
            frm = frm.get("address") or frm.get("name") or ""
        out.append({
            "id": str(m.get("id") or m.get("_id") or ""),
            "from": frm or "Unknown",
            "subject": m.get("subject") or "No Subject",
            "created_at": m.get("created_at") or m.get("createdAt") or "",
            "preview": (m.get("body_text") or "")[:120],
        })
    return out


def _tmio_message(mb, mid):
    r = _req("GET", f"{TMIO_BASE}/email/{mb['email']}/messages/{mid}")
    if r.status_code != 200:
        return None
    m = r.json() or {}
    frm = m.get("from")
    if isinstance(frm, dict):
        frm = frm.get("address") or frm.get("name") or ""
    return {
        "id": str(m.get("id") or mid),
        "from": frm or "Unknown",
        "subject": m.get("subject") or "No Subject",
        "created_at": m.get("created_at") or m.get("createdAt") or "",
        "html": m.get("body_html") or m.get("html") or "",
        "text": m.get("body_text") or m.get("text") or m.get("body") or "",
    }


# ---------------------------------------------------------------------------
#  PROVIDER: mail.tm  (1 domain, custom names)
# ---------------------------------------------------------------------------
MTM_BASE = "https://api.mail.tm"


def _mtm_domains():
    r = _req("GET", f"{MTM_BASE}/domains")
    if r.status_code == 200:
        return [d["domain"] for d in r.json().get("hydra:member", []) if d.get("domain")]
    return []


def _mtm_create(name, domain):
    doms = _mtm_domains()
    if not doms:
        raise ProviderError("mail.tm domain list nahi de raha.")
    domain = domain if domain in doms else doms[0]
    local = name or _rand(12)
    email = f"{local}@{domain}"
    password = f"Temp@{_rand(8)}"
    r = _req("POST", f"{MTM_BASE}/accounts", json={"address": email, "password": password})
    if r.status_code == 422:
        raise ProviderError(f"<code>{email}</code> available nahi hai — koi aur naam try karein.")
    if r.status_code != 201:
        raise ProviderError(f"mail.tm error (HTTP {r.status_code}).")
    t = _req("POST", f"{MTM_BASE}/token", json={"address": email, "password": password})
    if t.status_code != 200:
        raise ProviderError("Account bana par token nahi mila.")
    return {
        "email": email,
        "provider": "mailtm",
        "token": t.json().get("token", ""),
        "password": password,
        "meta": {},
    }


def _mtm_headers(mb):
    return {"Authorization": f"Bearer {mb.get('token','')}"}


def _mtm_messages(mb):
    r = _req("GET", f"{MTM_BASE}/messages", headers=_mtm_headers(mb))
    if r.status_code == 401:
        return []
    if r.status_code != 200:
        return []
    out = []
    for m in r.json().get("hydra:member", []):
        frm = m.get("from") or {}
        if isinstance(frm, dict):
            frm = frm.get("address", "Unknown")
        out.append({
            "id": str(m.get("id")),
            "from": frm,
            "subject": m.get("subject") or "No Subject",
            "created_at": m.get("createdAt") or "",
            "preview": m.get("intro") or "",
        })
    return out


def _mtm_message(mb, mid):
    r = _req("GET", f"{MTM_BASE}/messages/{mid}", headers=_mtm_headers(mb))
    if r.status_code != 200:
        return None
    m = r.json()
    frm = m.get("from") or {}
    if isinstance(frm, dict):
        frm = frm.get("address", "Unknown")
    html = ""
    if m.get("html"):
        html = m["html"][0] if isinstance(m["html"], list) else m["html"]
    return {
        "id": str(m.get("id") or mid),
        "from": frm,
        "subject": m.get("subject") or "No Subject",
        "created_at": m.get("createdAt") or "",
        "html": html,
        "text": m.get("text") or "",
    }


# ---------------------------------------------------------------------------
#  PROVIDER: inboxes.com  (18 domains, custom names via catch-all)
# ---------------------------------------------------------------------------
INB_BASE = "https://inboxes.com/api/v2"


def _inb_domains():
    r = _req("GET", f"{INB_BASE}/domain")
    if r.status_code == 200:
        return [d["qdn"] for d in r.json().get("domains", []) if d.get("qdn")]
    return []


def _inb_create(name, domain):
    doms = _inb_domains()
    if name:
        domain = domain or (random.choice(doms) if doms else "inboxbear.com")
        email = f"{name}@{domain}"
        # touch the inbox so the provider registers it
        _req("GET", f"{INB_BASE}/inbox/{email}")
        return {"email": email, "provider": "inboxes", "token": "", "password": "", "meta": {}}
    # random inbox — if a domain was requested, build the address locally so the
    # user really gets the domain they picked (the API ignores ?domain=).
    if domain:
        import random as _rnd, string as _str
        nm = "".join(_rnd.choice(_str.ascii_lowercase + _str.digits)
                     for _ in range(10))
        email = f"{nm}@{domain}"
        _req("GET", f"{INB_BASE}/inbox/{email}")
        return {"email": email, "provider": "inboxes", "token": "",
                "password": "", "meta": {}}
    r = _req("POST", f"{INB_BASE}/inbox", json={})
    if r.status_code != 200 or not r.json().get("inbox"):
        raise ProviderError(f"inboxes.com error (HTTP {r.status_code}).")
    return {"email": r.json()["inbox"], "provider": "inboxes", "token": "", "password": "", "meta": {}}


def _inb_messages(mb):
    r = _req("GET", f"{INB_BASE}/inbox/{mb['email']}")
    if r.status_code != 200:
        return []
    out = []
    for m in r.json().get("msgs", []) or []:
        out.append({
            "id": str(m.get("uid")),
            "from": m.get("f") or "Unknown",
            "subject": m.get("s") or "No Subject",
            "created_at": m.get("cr") or "",
            "preview": m.get("ph") or "",
        })
    return out


def _inb_message(mb, mid):
    r = _req("GET", f"{INB_BASE}/message/{mid}")
    if r.status_code != 200:
        return None
    m = r.json()
    if not isinstance(m, dict) or not m.get("uid"):
        return None
    return {
        "id": str(m.get("uid") or mid),
        "from": m.get("f") or "Unknown",
        "subject": m.get("s") or "No Subject",
        "created_at": m.get("cr") or "",
        "html": m.get("html") or "",
        "text": m.get("text") or m.get("body") or "",
    }


# ---------------------------------------------------------------------------
#  PROVIDER: maildrop.cc  (1 domain, custom names)
# ---------------------------------------------------------------------------
MD_BASE = "https://api.maildrop.cc/graphql"


def _md_graphql(query):
    r = _req("POST", MD_BASE, json={"query": query})
    if r.status_code != 200:
        return {}
    return r.json().get("data") or {}


def _md_domains():
    return ["maildrop.cc"]


def _md_create(name, domain):
    local = name or _rand(10)
    return {"email": f"{local}@maildrop.cc", "provider": "maildrop",
            "token": local, "password": "", "meta": {"mailbox": local}}


def _md_messages(mb):
    local = mb.get("meta", {}).get("mailbox") or mb["email"].split("@")[0]
    q = '{ inbox(mailbox:"%s") { id subject mailfrom date } }' % local.replace('"', "")
    data = _md_graphql("query " + q)
    out = []
    for m in data.get("inbox") or []:
        out.append({
            "id": str(m.get("id")),
            "from": m.get("mailfrom") or "Unknown",
            "subject": m.get("subject") or "No Subject",
            "created_at": (m.get("date") or "").replace("T", " ")[:19],
            "preview": "",
        })
    return out


def _md_message(mb, mid):
    local = mb.get("meta", {}).get("mailbox") or mb["email"].split("@")[0]
    q = '{ message(mailbox:"%s", id:"%s") { id subject mailfrom date html data } }' % (
        local.replace('"', ""), str(mid).replace('"', ""))
    data = _md_graphql("query " + q)
    m = data.get("message")
    if not m:
        return None
    return {
        "id": str(m.get("id") or mid),
        "from": m.get("mailfrom") or "Unknown",
        "subject": m.get("subject") or "No Subject",
        "created_at": (m.get("date") or "").replace("T", " ")[:19],
        "html": m.get("html") or "",
        "text": m.get("data") or "",
    }


# ---------------------------------------------------------------------------
#  PROVIDER: guerrillamail  (1 API domain, custom names)
# ---------------------------------------------------------------------------
GM_BASE = "https://api.guerrillamail.com/ajax.php"


def _gm_domains():
    return ["guerrillamailblock.com"]


def _gm_create(name, domain):
    local = name or _rand(10)
    r = _req("GET", GM_BASE, params={"f": "set_email_user", "email_user": local, "lang": "en"})
    if r.status_code != 200:
        raise ProviderError(f"guerrillamail error (HTTP {r.status_code}).")
    d = r.json()
    email = d.get("email_addr")
    if not email:
        raise ProviderError("guerrillamail ne email nahi di.")
    return {"email": email, "provider": "guerrilla", "token": d.get("sid_token", ""),
            "password": "", "meta": {}}


def _gm_messages(mb):
    r = _req("GET", GM_BASE, params={"f": "check_email", "seq": 0, "sid_token": mb.get("token", "")})
    if r.status_code != 200:
        return []
    out = []
    for m in r.json().get("list", []) or []:
        out.append({
            "id": str(m.get("mail_id")),
            "from": m.get("mail_from") or "Unknown",
            "subject": m.get("mail_subject") or "No Subject",
            "created_at": _iso(m.get("mail_timestamp")),
            "preview": m.get("mail_excerpt") or "",
        })
    return out


def _gm_message(mb, mid):
    r = _req("GET", GM_BASE, params={"f": "fetch_email", "email_id": mid, "sid_token": mb.get("token", "")})
    if r.status_code != 200:
        return None
    m = r.json()
    if not m.get("mail_id"):
        return None
    return {
        "id": str(m.get("mail_id") or mid),
        "from": m.get("mail_from") or "Unknown",
        "subject": m.get("mail_subject") or "No Subject",
        "created_at": _iso(m.get("mail_timestamp")),
        "html": m.get("mail_body") if m.get("content_type") == "html" else "",
        "text": m.get("mail_body") or "",
    }


# ---------------------------------------------------------------------------
#  registry
# ---------------------------------------------------------------------------
PROVIDERS = {
    "tempmailio": {
        "label": "temp-mail.io",
        "domains": _tmio_domains,
        "create": _tmio_create,
        "messages": _tmio_messages,
        "message": _tmio_message,
        "custom": True,
    },
    "mailtm": {
        "label": "mail.tm",
        "domains": _mtm_domains,
        "create": _mtm_create,
        "messages": _mtm_messages,
        "message": _mtm_message,
        "custom": True,
    },
    "inboxes": {
        "label": "inboxes.com",
        "domains": _inb_domains,
        "create": _inb_create,
        "messages": _inb_messages,
        "message": _inb_message,
        "custom": True,
    },
    "maildrop": {
        "label": "maildrop.cc",
        "domains": _md_domains,
        "create": _md_create,
        "messages": _md_messages,
        "message": _md_message,
        "custom": True,
    },
    "guerrilla": {
        "label": "guerrillamail",
        "domains": _gm_domains,
        "create": _gm_create,
        "messages": _gm_messages,
        "message": _gm_message,
        "custom": True,
    },
}

DEFAULT_PROVIDER = "mailtm"


# ---------------------------------------------------------------------------
#  public API used by the bot
# ---------------------------------------------------------------------------

TRUSTED_PROVIDER_ORDER = ["mailtm", "maildrop", "tempmailio", "inboxes", "guerrilla"]


def all_domains():
    """Return [{provider,label,domain}] ordered with trusted providers first."""
    rows = []
    ordered_keys = [k for k in TRUSTED_PROVIDER_ORDER if k in PROVIDERS] + [
        k for k in PROVIDERS if k not in TRUSTED_PROVIDER_ORDER
    ]
    for key in ordered_keys:
        p = PROVIDERS[key]
        for d in _cached(key, p["domains"]):
            if (d or "").strip().lower() in BLOCKED_DOMAINS:
                continue
            rows.append({"provider": key, "label": p["label"], "domain": d})
    return rows


def provider_for_domain(domain):
    domain = (domain or "").strip().lower()
    for key, p in PROVIDERS.items():
        if domain in [d.lower() for d in _cached(key, p["domains"])]:
            return key
    return None


def create(provider=None, name=None, domain=None):
    """Create a mailbox. Returns dict(email, provider, token, password, meta)."""
    name = _clean_name(name)
    domain = (domain or "").strip().lower() or None

    if domain:
        found = provider_for_domain(domain)
        if not found:
            raise ProviderError(
                f"<code>{domain}</code> kisi bhi free provider ka domain nahi hai. "
                f"/domain se valid list dekhein."
            )
        provider = found
    provider = provider or DEFAULT_PROVIDER
    if provider not in PROVIDERS:
        raise ProviderError(f"Unknown provider: {provider}")

    if name and len(name) < 3:
        raise ProviderError("Username kam se kam 3 characters ka hona chahiye.")
    if name and len(name) > 24:
        raise ProviderError("Username 24 characters se zyada nahi ho sakta.")

    mb = PROVIDERS[provider]["create"](name, domain)
    mb.setdefault("meta", {})
    mb.setdefault("password", "")
    mb.setdefault("token", "")
    return mb


def fetch_messages(mb):
    """Normalised message headers. Returns None on rate-limit (caller backs off)."""
    p = PROVIDERS.get(mb.get("provider", "mailtm"))
    if not p:
        return []
    try:
        return p["messages"](mb)
    except RateLimited:
        return None
    except Exception as e:
        print(f"[{mb.get('provider')}] fetch_messages error: {e}")
        return []


def fetch_message(mb, msg_id):
    """Normalised full message or None."""
    p = PROVIDERS.get(mb.get("provider", "mailtm"))
    if not p:
        return None
    try:
        return p["message"](mb, msg_id)
    except Exception as e:
        print(f"[{mb.get('provider')}] fetch_message error: {e}")
        return None


# ==========================================================================
#  SECTION 2 / 4  --  RICH MESSAGE LAYER
# ==========================================================================

# -*- coding: utf-8 -*-
"""
Telegram RICH MESSAGES layer (Bot API sendRichMessage).

Supports: <h1>-<h5>, <p>, <table bordered striped compact>, <details><summary>,
<mark>, <u>, <sub>, <sup>, <tg-spoiler>, <hr/>, <footer>, <tg-emoji>,
<tg-button-row>/<tg-button>, and <video src="tg://video?id=..."> media.

The bot itself runs on MTProto (Telethon) because MTProto:443 is blocked in this
sandbox - but the *sending* of rich messages goes over plain HTTPS to
api.telegram.org, which works fine. Updates still arrive through Telethon, so
callback buttons on rich messages keep working.
"""
import json
import os
import re
import time

import requests

BOT_TOKEN = os.getenv("BOT_TOKEN", "")
API = f"https://api.telegram.org/bot{BOT_TOKEN}"

# -- capability cache ---------------------------------------------------
_RICH_OK = None            # None = untested, True = works, False = disabled
_RICH_OFF_UNTIL = 0.0
_RICH_FAILS = 0

_SESSION = requests.Session()


def _unsupported(msg: str) -> bool:
    m = (msg or "").lower()
    return any(k in m for k in ("unknown method", "method not found",
                                "no such method", "not implemented",
                                "404 not found"))


def rich_ready() -> bool:
    global _RICH_OK
    if _RICH_OK is False and time.time() >= _RICH_OFF_UNTIL:
        _RICH_OK = None
    return _RICH_OK is not False


# -- detection ----------------------------------------------------------
_RICH_TAG = re.compile(
    r"<(h[1-5]|table|details|summary|tg-button-row|tg-button|hr|footer|mark|"
    r"tg-spoiler|tg-slideshow|tg-collage|video|img|audio)\b", re.I)


def is_rich(text: str) -> bool:
    """Does this HTML use rich-only tags?"""
    return bool(text) and bool(_RICH_TAG.search(text))


# -- plain fallback -----------------------------------------------------
def to_plain(s: str) -> str:
    """Rich HTML -> something sendMessage(parse_mode=HTML) understands."""
    if not s:
        return s
    s = re.sub(r"<tg-emoji[^>]*>(.*?)</tg-emoji>", r"\1", s, flags=re.S)
    s = re.sub(r"<tg-button-row[^>]*>", "", s)
    s = re.sub(r"</tg-button-row>", "", s)
    s = re.sub(r"<tg-button[^>]*>.*?</tg-button>", "", s, flags=re.S)
    s = re.sub(r"<(?:video|img|audio|tg-collage|tg-slideshow|tg-map)\b[^>]*/?>", "", s)
    s = re.sub(r"</(?:video|img|audio|tg-collage|tg-slideshow|tg-map)>", "", s)
    s = re.sub(r"<h[1-6][^>]*>(.*?)</h[1-6]>", r"\n<b>\1</b>\n", s, flags=re.S)
    s = re.sub(r"<hr\s*/?>", "\n" + "\u2500" * 16 + "\n", s)
    s = re.sub(r"<footer[^>]*>(.*?)</footer>", r"\n\1", s, flags=re.S)
    s = re.sub(r"</tr>", "\n", s)
    s = re.sub(r"<tr[^>]*>", "", s)
    s = re.sub(r"</td>\s*<td[^>]*>", "  \u2022  ", s)
    s = re.sub(r"</?t[dh][^>]*>", "", s)
    s = re.sub(r"</?table[^>]*>", "", s)
    s = re.sub(r"<summary[^>]*>(.*?)</summary>",
               lambda m: "\n\u25b8 " + m.group(1) + "\n", s, flags=re.S)
    s = re.sub(r"</?details[^>]*>", "", s)
    s = re.sub(r"</?mark[^>]*>", "", s)
    s = re.sub(r"</?u[^>]*>", "", s)
    s = re.sub(r"</?sub[^>]*>", "", s)
    s = re.sub(r"</?sup[^>]*>", "", s)
    s = re.sub(r"</?blockquote[^>]*>", "\n", s)
    s = re.sub(r"</p>", "\n", s)
    s = re.sub(r"<p[^>]*>", "", s)
    s = re.sub(r"<br\s*/?>", "\n", s)
    s = re.sub(r"\n{3,}", "\n\n", s)
    return s.strip()


# -- low level API ------------------------------------------------------
def _markup_json(reply_markup):
    """telegram.InlineKeyboardMarkup -> plain dict (icon + style preserved)."""
    if not reply_markup:
        return None
    if isinstance(reply_markup, dict):
        return reply_markup
    try:
        return reply_markup.to_dict()
    except Exception:
        return None


def send_rich(chat_id, html, reply_markup=None, media=None, files=None,
              timeout=90):
    """Send a rich message. `media` = list of InputRichMessageMedia dicts,
    `files` = {attach_name: file_object}. Returns dict or None on failure."""
    global _RICH_OK, _RICH_FAILS, _RICH_OFF_UNTIL
    if not rich_ready():
        return None

    rich = {"html": html}
    if media:
        rich["media"] = media
    payload = {"chat_id": chat_id, "rich_message": rich}
    mk = _markup_json(reply_markup)
    if mk:
        payload["reply_markup"] = mk

    try:
        if files:
            data = {k: (json.dumps(v) if isinstance(v, (dict, list)) else str(v))
                    for k, v in payload.items()}
            r = _SESSION.post(f"{API}/sendRichMessage", data=data,
                              files=files, timeout=timeout)
        else:
            r = _SESSION.post(f"{API}/sendRichMessage", json=payload,
                              timeout=timeout)
        d = r.json()
        if d.get("ok"):
            _RICH_OK = True
            _RICH_FAILS = 0
            return d["result"]
        desc = d.get("description", "")
        if _unsupported(desc):
            _RICH_OK = False
        else:
            _RICH_FAILS += 1
            if _RICH_FAILS >= 6:
                _RICH_OFF_UNTIL = time.time() + 600
                _RICH_FAILS = 0
        print(f"rich send failed: {desc[:200]}")
        return None
    except Exception as e:
        print(f"rich send error: {e}")
        return None


def edit_rich(chat_id, message_id, html, reply_markup=None, timeout=60):
    if not rich_ready():
        return None
    payload = {"chat_id": chat_id, "message_id": message_id,
               "rich_message": {"html": html}}
    mk = _markup_json(reply_markup)
    if mk:
        payload["reply_markup"] = mk
    try:
        r = _SESSION.post(f"{API}/editMessageText", json=payload, timeout=timeout)
        d = r.json()
        if d.get("ok"):
            return d["result"]
        print(f"rich edit failed: {d.get('description','')[:160]}")
        return None
    except Exception as e:
        print(f"rich edit error: {e}")
        return None


# -- layout helpers -----------------------------------------------------
def em(name, fallback="\u2b50"):
    """Premium emoji tag by name (uses the global PREMIUM table)."""
    try:
        item = PREMIUM.get(name)
        if item:
            return '<tg-emoji emoji-id="%s">%s</tg-emoji>' % (item[0], item[1])
    except Exception:
        pass
    return fallback


def hero(title, subtitle=None, icon="fire", tag=None):
    out = "<h1>" + em(icon, "\U0001F525") + " " + title + "</h1>"
    if tag:
        out += "<p><mark><b>" + tag + "</b></mark></p>"
    if subtitle:
        out += "<blockquote>" + subtitle + "</blockquote>"
    return out


def sec(title, icon="star"):
    return "<h3>" + em(icon, "\u2b50") + " " + title + "</h3>"


def subsec(title, icon="star"):
    return "<h4>" + em(icon, "\u2b50") + " " + title + "</h4>"


def divider():
    return "<hr/>"


# Two independent palettes: left edge and right edge always differ.
_L_ICONS = ["sparkles", "rocket", "diamond", "fire", "bolt", "crown", "gift",
            "heart", "star", "party", "cool", "money", "slot", "hundred",
            "globe", "bird", "eyes", "bell", "like", "bag", "card", "cash"]
_R_ICONS = ["star", "sparkles", "check", "shield", "diamond", "fire", "crown",
            "bolt", "gift", "heart", "party", "cool", "money", "slot",
            "hundred", "globe", "bird", "eyes", "bell", "like", "bag", "card"]


def _edge(text, icon, side="left"):
    """Premium emoji on ONE side only (left = start, right = end)."""
    e = em(icon, "\u2b50")
    t = str(text)
    return (e + " " + t) if side == "left" else (t + " " + e)


def _pair_icons(i, n=1):
    """Return (left_icon, right_icon) guaranteed different, varied per row."""
    l = _L_ICONS[i % len(_L_ICONS)]
    r = _R_ICONS[(i + n) % len(_R_ICONS)]
    if r == l:
        r = _R_ICONS[(i + n + 1) % len(_R_ICONS)]
    return l, r


def _row(cells, i):
    """Emoji only at the two outer edges of the row (first cell / last cell)."""
    cells = [str(c) for c in cells]
    if not cells:
        return "<tr></tr>"
    l, r = _pair_icons(i)
    if len(cells) == 1:
        return "<tr><td>" + _edge(cells[0], l, "left") + " "
        + _edge("", r, "right") + "</td></tr>"
    out = [_edge(cells[0], l, "left")]
    out += cells[1:-1]
    out.append(_edge(cells[-1], r, "right"))
    return "<tr>" + "".join("<td>" + c + "</td>" for c in out) + "</tr>"


def _head_row(headers):
    hs = [str(h) for h in headers]
    if not hs:
        return ""
    l, r = _pair_icons(0, 7)
    if len(hs) == 1:
        return "<tr><th><b>" + _edge(hs[0], l, "left") + " "
        + _edge("", r, "right") + "</b></th></tr>"
    out = [_edge(hs[0], l, "left")]
    out += hs[1:-1]
    out.append(_edge(hs[-1], r, "right"))
    return "<tr>" + "".join("<th><b>" + c + "</b></th>" for c in out) + "</tr>"


def kv_table(rows, head=None):
    """2-column table; premium emoji only at the two outer edges of each row."""
    out = ["<table bordered striped compact>"]
    if head:
        out.append(_head_row(head))
    for i, (k, v) in enumerate(rows):
        out.append(_row([k, v], i + 1))
    out.append("</table>")
    return "".join(out)


def grid_table(headers, rows):
    """N-column table; premium emoji only at the two outer edges of each row."""
    out = ["<table bordered striped compact>"]
    out.append(_head_row(headers))
    for i, r in enumerate(rows):
        out.append(_row(r, i + 1))
    out.append("</table>")
    return "".join(out)


def fold(summary, body, icon="info", open_=False):
    op = " open" if open_ else ""
    return ("<details" + op + "><summary>" + em(icon, "\u2139\ufe0f")
            + " <b>" + summary + "</b></summary>" + body + "</details>")


def note(text, icon="info"):
    return "<blockquote>" + em(icon, "\u2139\ufe0f") + " " + text + "</blockquote>"


def bullet(text, icon="check"):
    return "<p>" + em(icon, "\u2705") + " " + text + "</p>"


def statline(items):
    """Accepts ("icon","label","value") triples, ("label","value") pairs or raw strings."""
    parts = []
    for it in items:
        if isinstance(it, (tuple, list)):
            if len(it) == 3:
                i, l, v = it
                parts.append(em(i, "\u2b50") + " <b>" + str(v) + "</b> <i>"
                             + str(l) + "</i>")
            elif len(it) == 2:
                l, v = it
                parts.append(em("star", "\u2b50") + " <b>" + str(v)
                             + "</b> <i>" + str(l) + "</i>")
            else:
                parts.append(" ".join(str(x) for x in it))
        else:
            parts.append(str(it))
    return "<p>" + "  \u2502  ".join(parts) + "</p>"


def pbar(pct, width=12):
    pct = max(0, min(100, int(pct)))
    fill = int(round(width * pct / 100.0))
    return "\u25b0" * fill + "\u25b1" * (width - fill)


def style(html):
    """Breathing space after block-level tags (premium look)."""
    if not html:
        return html
    return re.sub(r"</(h[1-5]|blockquote|details|table|footer)>",
                  r"</\1><p>\u200b</p>", html)


def footer(text):
    return "<hr/><footer>" + em("robot", "\U0001F916") + " " + text + "</footer>"


# ==========================================================================
#  SECTION 3 / 4  --  BOT LOGIC
# ==========================================================================

import requests
import asyncio
import json
import random
import string
import re
import os
import tempfile
import sqlite3
import shutil
import time
from html import unescape, escape as _escape
from datetime import datetime
from contextlib import contextmanager
from telegram import (Update, InlineKeyboardButton, InlineKeyboardMarkup, Bot,
                      KeyboardButton, ReplyKeyboardMarkup)


# ==================== PREMIUM EMOJI ENGINE (inlined) ====================
# Har emoji premium <tg-emoji> ban jata hai. Koi normal emoji nahi bachta.
# Saare IDs live Telegram API par verify kiye gaye hain.

PREMIUM = {
    "angry": ("6332476463844951514", "😠"),
    "bag": ("6077678113125306912", "🛍️"),
    "bell": ("6264510702329797113", "🔔"),
    "bird": ("6073263818752922517", "🐦"),
    "bolt": ("6102879254641382280", "⚡"),
    "camera": ("5244481838117826503", "📷"),
    "card": ("5472250091332993630", "💳"),
    "cash": ("5334818215967076232", "💸"),
    "chat": ("6147526710993621965", "💬"),
    "check": ("6269530591385882451", "✅"),
    "clipboard": ("5203910550542631009", "📋"),
    "clock": ("5386367538735104399", "🕐"),
    "computer": ("5039579582764680065", "🖥️"),
    "cross": ("6271611232457855630", "❌"),
    "crown": ("6010403703905850569", "👑"),
    "diamond": ("6271512469684883558", "💎"),
    "doc": ("5251276970301335582", "📄"),
    "eyes": ("5933785498844666810", "👀"),
    "fire": ("5289722755871162900", "🔥"),
    "folder": ("5444965220663458467", "📁"),
    "free": ("6176861049862493512", "🆓"),
    "gear": ("5828049232287767432", "⚙️"),
    "gift": ("5203996991054432397", "🎁"),
    "globe": ("6269490656779965144", "🌐"),
    "heart": ("6082500510995191781", "❤️"),
    "hourglass": ("4958526153955476488", "⌛"),
    "hundred": ("6104961313052561120", "💯"),
    "id": ("5888781182249738113", "🆔"),
    "inbox": ("5953835475629251780", "📥"),
    "info": ("5323442290708985472", "ℹ️"),
    "like": ("6122823747029176731", "👍"),
    "link": ("6084584811379299518", "🔗"),
    "loading": ("5359664288241829619", "⏳"),
    "lock": ("5296369303661067030", "🔒"),
    "mail": ("6215361789538866270", "📧"),
    "money": ("5224257782013769471", "💰"),
    "one": ("5305763715692377402", "1️⃣"),
    "party": ("6129579803600231171", "🎉"),
    "phone": ("5330237710655306682", "📱"),
    "refresh": ("6078154631156864129", "🔄"),
    "robot": ("6305545343861791256", "🤖"),
    "rocket": ("6129639980387015660", "🚀"),
    "satellite": ("5447448489149625830", "📡"),
    "shield": ("6114136544312824398", "🛡️"),
    "slot": ("5280592870875612496", "🎰"),
    "smile": ("6215173330668884439", "😊"),
    "sparkles": ("6285088169817805553", "✨"),
    "star": ("6104835156978180672", "⭐"),
    "stats": ("6239930832128056797", "📊"),
    "three": ("5240273732240433933", "3️⃣"),
    "user": ("6044381091400257627", "👤"),
    "users": ("5453957997418004470", "👥"),
    "warning": ("6267039884016358504", "⚠️"),
    "wave": ("6044079404307452322", "👋"),
    "grin": ("5249448542593883237", "\U0001F604"),
    "globe2": ("6082329652901187712", "\U0001F310"),
    "cool": ("5316847419965579451", "\U0001F60E"),
    "robot2": ("5355051922862653659", "\U0001F916"),
}

# unicode char -> premium name (longest sequences first at replace time)
CHAR2NAME = {
    "\u2705": "check", "\u2714\uFE0F": "check", "\u2714": "check",
    "\u274C": "cross", "\u26D4": "cross", "\U0001F6AB": "cross",
    "\u26A0\uFE0F": "warning", "\u26A0": "warning",
    "\u2139\uFE0F": "info", "\u2139": "info",
    "\U0001F514": "bell", "\U0001F4E2": "bell",
    "\U0001F504": "refresh", "\U0001F501": "refresh",
    "\u231B": "hourglass", "\u23F3": "hourglass", "\u23F0": "clock",
    "\U0001F512": "lock", "\U0001F510": "lock", "\U0001F513": "lock",
    "\U0001F6E1\uFE0F": "shield", "\U0001F6E1": "shield",
    "\u2699\uFE0F": "gear", "\u2699": "gear", "\u270F\uFE0F": "gear",
    "\u270F": "gear", "\U0001F58C": "gear", "\U0001F58B": "gear",
    "\u26A1\uFE0F": "bolt", "\u26A1": "bolt", "\U0001F50C": "bolt",
    "\U0001F525": "fire", "\u2728": "sparkles", "\U0001F31F": "star",
    "\u2B50": "star", "\u2764\uFE0F": "heart", "\u2764": "heart",
    "\U0001F495": "heart", "\U0001F498": "heart", "\U0001F339": "heart",
    "\U0001F680": "rocket", "\u2604\uFE0F": "rocket", "\u2604": "rocket",
    "\U0001F48E": "diamond", "\U0001F451": "crown",
    "\U0001F381": "gift", "\U0001F3B0": "slot", "\U0001F389": "party",
    "\U0001F3C6": "stats", "\U0001F947": "stats",
    "\U0001F4E7": "mail", "\U0001F4E8": "mail", "\U0001F4E9": "mail",
    "\U0001F4EC": "mail", "\U0001F4ED": "mail", "\U0001F4EE": "mail",
    "\U0001F48C": "mail", "\u2709\uFE0F": "mail", "\u2709": "mail",
    "\U0001F4E4": "mail", "\U0001F4E5": "inbox", "\U0001F4E6": "folder",
    "\U0001F4C4": "doc", "\U0001F4DC": "doc", "\U0001F4C1": "folder",
    "\U0001F4C2": "folder", "\U0001F4CB": "clipboard",
    "\U0001F4CC": "clipboard", "\U0001F516": "clipboard",
    "\U0001F4CD": "clipboard", "\U0001F5D2\uFE0F": "clipboard",
    "\U0001F194": "id", "\U0001F464": "user", "\U0001F465": "users",
    "\U0001F916": "robot", "\U0001F44B": "wave", "\U0001F60A": "smile",
    "\U0001F600": "smile", "\U0001F60E": "smile", "\U0001F970": "smile",
    "\U0001F642": "smile", "\U0001F620": "angry", "\U0001F621": "angry",
    "\U0001F92C": "angry", "\U0001F926\u200D\u2642\uFE0F": "angry",
    "\U0001F310": "globe", "\U0001F30D": "globe", "\U0001F30F": "globe",
    "\U0001F5FA\uFE0F": "globe", "\U0001F517": "link",
    "\U0001F4E1": "satellite", "\U0001F5A5\uFE0F": "computer",
    "\U0001F4BB": "computer", "\U0001F468\u200D\U0001F4BB": "computer",
    "\U0001F4F1": "phone", "\U0001F4F2": "phone", "\U0001F4F7": "camera",
    "\U0001F4F8": "camera", "\U0001F426": "bird", "\U0001F4AC": "chat",
    "\U0001F4AD": "chat", "\U0001F440": "eyes", "\U0001F441\uFE0F": "eyes",
    "\U0001F50D": "eyes", "\U0001F44D": "like", "\U0001F44E": "cross",
    "\U0001F4CA": "stats", "\U0001F4C8": "stats", "\U0001F4C9": "stats",
    "\U0001F550": "clock", "\U0001F551": "clock", "\U0001F552": "clock",
    "\U0001F553": "clock", "\U0001F5D3\uFE0F": "clock",
    "\U0001F4C5": "clock", "\U0001F4C6": "clock", "\U0001F5D3": "clock",
    "1\uFE0F\u20E3": "one", "3\uFE0F\u20E3": "three",
    "\U0001F4B0": "money", "\U0001F4B5": "cash", "\U0001F4B8": "cash",
    "\U0001F4B3": "card", "\U0001F3E6": "card", "\U0001F6CD\uFE0F": "bag",
    "\U0001F6CD": "bag", "\U0001F6D2": "bag", "\U0001F193": "free",
    "\U0001F4AF": "hundred", "\U0001F447": "like", "\u2795": "sparkles",
    "\u2796": "cross", "\u2B05\uFE0F": "wave", "\u2B05": "wave",
    "\u27A1\uFE0F": "wave", "\u27A1": "wave", "\U0001F9F9": "cross",
    "\U0001F5D1\uFE0F": "cross", "\U0001F5D1": "cross",
    "\U0001F3B2": "slot", "\U0001F195": "sparkles",
    "\u2694\uFE0F": "bolt", "\U0001F4A1": "info",
}

# Button labels: unicode fallback (used only if icons are off)
BTN = {k: v[1] for k, v in PREMIUM.items()}
BTN.update({
    "pencil": "\u270F\uFE0F", "broom": "\U0001F9F9", "scroll": "\U0001F4DC",
    "dice": "\U0001F3B2", "search": "\U0001F50E", "new": "\U0001F195",
    "inbox": "\U0001F4E5", "outbox": "\U0001F4E4",
})

_EMOJI_RE = re.compile(
    "[\U0001F000-\U0001FAFF\u2600-\u27BF\u2B00-\u2BFF\u2190-\u21FF\u2300-\u23FF]"
)


def pe(name: str, fallback: str | None = None) -> str:
    """Premium emoji tag for message text."""
    item = PREMIUM.get(name)
    if not item:
        return fallback or ""
    eid, uni = item
    return f'<tg-emoji emoji-id="{eid}">{fallback or uni}</tg-emoji>'


def btn(name: str, fallback: str | None = None) -> str:
    """Unicode fallback character for a button icon."""
    return BTN.get(name, fallback or "")


def btn_icon(name: str) -> str:
    """Custom emoji id for an inline button icon."""
    item = PREMIUM.get(name)
    return item[0] if item else PREMIUM["star"][0]


def pr(text: str) -> str:
    """Convert EVERY unicode emoji in `text` into its premium tg-emoji tag."""
    if not isinstance(text, str) or not text:
        return text
    if "<tg-emoji" in text:
        return text

    out = []
    i = 0
    n = len(text)
    keys = sorted(CHAR2NAME, key=len, reverse=True)
    while i < n:
        for k in keys:
            if text.startswith(k, i):
                name = CHAR2NAME[k]
                eid, uni = PREMIUM[name]
                out.append(f'<tg-emoji emoji-id="{eid}">{k}</tg-emoji>')
                i += len(k)
                break
        else:
            ch = text[i]
            # unknown emoji -> best-effort star so nothing normal is left
            if _EMOJI_RE.match(ch):
                eid, uni = PREMIUM["star"]
                out.append(f'<tg-emoji emoji-id="{eid}">{ch}</tg-emoji>')
            elif ch == "\uFE0F":
                pass  # stray variation selector
            else:
                out.append(ch)
            i += 1
    return "".join(out)


def esc(text) -> str:
    """HTML-escape dynamic text."""
    return _escape(str(text), quote=False)


def cut(text, limit: int = 3900) -> str:
    s = esc(text)
    if len(s) <= limit:
        return s
    return s[: limit - 20] + "\n<i>…truncated</i>"


# ---------------------------------------------------------------------
#  Inline buttons: premium icon + colour (Bot API supports
#  icon_custom_emoji_id and style on InlineKeyboardButton)
# ---------------------------------------------------------------------
PRIMARY, SUCCESS, DANGER = "primary", "success", "danger"
USE_BUTTON_ICONS = True


class PButton(InlineKeyboardButton):
    """InlineKeyboardButton + icon_custom_emoji_id + style."""

    __slots__ = ("_icon", "_style")

    def __init__(self, text, callback_data=None, url=None,
                 icon=None, style=None, **kwargs):
        super().__init__(text=text, callback_data=callback_data, url=url, **kwargs)
        self._icon = icon
        self._style = style

    def to_dict(self, recursive: bool = True):
        d = super().to_dict(recursive=recursive)
        if USE_BUTTON_ICONS and self._icon:
            d["icon_custom_emoji_id"] = str(self._icon)
        if self._style:
            d["style"] = self._style
        return d


def B(text, cb=None, url=None, icon=None, style=None, **kw):
    """Shortcut: premium-icon button."""
    return PButton(text, callback_data=cb, url=url,
                   icon=btn_icon(icon) if icon else None,
                   style=style, **kw)


class RButton(KeyboardButton):
    """Reply-keyboard button + premium icon + colour (Bot API supports both)."""

    __slots__ = ("_icon", "_style")

    def __init__(self, text, icon=None, style=None, **kw):
        super().__init__(text=text, **kw)
        self._icon = icon
        self._style = style

    def to_dict(self, recursive: bool = True):
        d = super().to_dict(recursive=recursive)
        if self._icon:
            d["icon_custom_emoji_id"] = str(self._icon)
        if self._style:
            d["style"] = self._style
        return d


def R(text, icon=None, style=None):
    """Shortcut: colorful reply-keyboard button with premium emoji."""
    return RButton(text, icon=btn_icon(icon) if icon else None, style=style)


def patch_bot(bot_cls=None):
    """Auto-premiumize every HTML message/caption at the API boundary."""
    if bot_cls is None:
        from telegram import Bot as bot_cls

    if getattr(bot_cls, "_premium_patched", False):
        return

    def _wrap(fn, fields, positional_index=None):
        async def wrapper(self, *args, **kwargs):
            if kwargs.get("parse_mode") == "HTML":
                for f in fields:
                    v = kwargs.get(f)
                    if isinstance(v, str):
                        kwargs[f] = pr(v)
                if positional_index is not None and len(args) > positional_index:
                    idx = positional_index
                    if isinstance(args[idx], str):
                        args = args[:idx] + (pr(args[idx]),) + args[idx + 1:]
            return await fn(self, *args, **kwargs)
        wrapper.__name__ = getattr(fn, "__name__", "wrapper")
        return wrapper

    bot_cls.send_message = _wrap(bot_cls.send_message, ("text",), 1)
    bot_cls.edit_message_text = _wrap(bot_cls.edit_message_text, ("text",), 3)
    bot_cls.send_document = _wrap(bot_cls.send_document, ("caption",))
    bot_cls._premium_patched = True
# ==================== END PREMIUM EMOJI ENGINE ====================

from telegram.ext import (
    Application, CommandHandler, CallbackQueryHandler, MessageHandler, filters,
    ContextTypes,
)

# ==================== CONFIG ====================
BOT_TOKEN = os.getenv("BOT_TOKEN", "")

# Hardcoded admins — these can ALWAYS use every command + /allow /revoke /logs
ADMIN_IDS = [int(x) for x in (os.getenv("ADMIN_IDS") or "6652975223").replace(" ", "").split(",") if x]  # env ADMIN_IDS="id1,id2"

# SQLite database file (created next to the script on first run)
DB_PATH = os.getenv("DB_PATH") or os.path.join(os.path.dirname(os.path.abspath(__file__)), "tempmail_bot.db")

# In-memory cache rebuilt from DB on startup
temp_emails = {}

# ==================== DATABASE ====================

@contextmanager
def get_db(track=True):
    """Thread-safe SQLite context manager. Any real write flags the GitHub backup."""
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
        conn.commit()
        if track and conn.total_changes:
            hosting.mark_dirty()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db():
    """Create all tables if they don't already exist, and run migrations."""
    with get_db() as conn:
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS users (
                user_id     INTEGER PRIMARY KEY,
                username    TEXT,
                full_name   TEXT,
                first_seen  TEXT NOT NULL,
                last_active TEXT NOT NULL
            );""")

        # ── Migration: add full_name if upgrading from old schema ──
        existing_cols = [
            row[1] for row in conn.execute("PRAGMA table_info(users)").fetchall()
        ]
        if "full_name" not in existing_cols:
            conn.execute("ALTER TABLE users ADD COLUMN full_name TEXT")
            print("✅ Migration: added full_name column to users table.")

        # ── Migration: multi-provider columns on emails ──
        email_cols = [
            row[1] for row in conn.execute("PRAGMA table_info(emails)").fetchall()
        ]
        if email_cols:
            if "provider" not in email_cols:
                conn.execute("ALTER TABLE emails ADD COLUMN provider TEXT NOT NULL DEFAULT 'mailtm'")
                print("✅ Migration: added provider column to emails table.")
            if "meta" not in email_cols:
                conn.execute("ALTER TABLE emails ADD COLUMN meta TEXT")
                print("✅ Migration: added meta column to emails table.")

        conn.executescript("""

            CREATE TABLE IF NOT EXISTS allowed_users (
                user_id     INTEGER PRIMARY KEY,
                allowed_by  INTEGER NOT NULL,
                allowed_at  TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS emails (
                email_id    TEXT PRIMARY KEY,
                email       TEXT NOT NULL UNIQUE,
                token       TEXT NOT NULL,
                password    TEXT NOT NULL,
                created     TEXT NOT NULL,
                created_by  INTEGER NOT NULL,
                active      INTEGER NOT NULL DEFAULT 1,
                provider    TEXT NOT NULL DEFAULT 'mailtm',
                meta        TEXT
            );

            CREATE TABLE IF NOT EXISTS received_messages (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                email_id    TEXT NOT NULL,
                msg_id      TEXT NOT NULL UNIQUE,
                from_addr   TEXT,
                subject     TEXT,
                body        TEXT,
                otp         TEXT,
                links       TEXT,
                received_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS banned_users (
                user_id     INTEGER PRIMARY KEY,
                banned_by   INTEGER NOT NULL,
                banned_at   TEXT NOT NULL,
                reason      TEXT
            );

            CREATE TABLE IF NOT EXISTS force_join (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                chat_id     TEXT NOT NULL UNIQUE,
                title       TEXT,
                invite_link TEXT,
                added_by    INTEGER NOT NULL,
                added_at    TEXT NOT NULL,
                active      INTEGER NOT NULL DEFAULT 1
            );

            CREATE TABLE IF NOT EXISTS bot_settings (
                key   TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS domain_status (
                domain     TEXT PRIMARY KEY,
                provider   TEXT NOT NULL,
                working    INTEGER NOT NULL DEFAULT 1,
                updated_at TEXT NOT NULL
            );
        """)

        # ── Migration: store raw_html on received_messages for on-demand HTML export ──
        msg_cols = [
            row[1] for row in conn.execute("PRAGMA table_info(received_messages)").fetchall()
        ]
        if msg_cols and "raw_html" not in msg_cols:
            conn.execute("ALTER TABLE received_messages ADD COLUMN raw_html TEXT")
            print("✅ Migration: added raw_html column to received_messages table.")

    print("✅ Database initialized.")


# ── Access helpers ────────────────────────────────────────────

def is_admin(user_id: int) -> bool:
    return user_id in ADMIN_IDS


def is_maintenance() -> bool:
    try:
        with get_db(track=False) as conn:
            row = conn.execute(
                "SELECT value FROM bot_settings WHERE key = 'maintenance'"
            ).fetchone()
        return bool(row and row["value"] == "1")
    except Exception:
        return False


def set_maintenance(enabled: bool):
    with get_db() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO bot_settings (key, value) VALUES ('maintenance', ?)",
            ("1" if enabled else "0",),
        )


def maintenance_notice_text() -> str:
    return (
        "<b>Bot is under maintenance</b>\n"
        "You'll be notified as soon as bot gets back on."
    )


# Public mode: koi bhi Telegram user bina /allow ke bot use kar sakta hai.
# Band karna ho to env me: OPEN_ACCESS=0
OPEN_ACCESS = os.getenv("OPEN_ACCESS", "1").strip().lower() not in ("0", "false", "no", "off")


def is_allowed(user_id: int) -> bool:
    """Admins are always allowed; public mode allows everyone not banned, otherwise allowlist."""
    if is_admin(user_id):
        return True
    if is_banned(user_id):
        return False
    if OPEN_ACCESS:
        return True
    with get_db() as conn:
        row = conn.execute(
            "SELECT 1 FROM allowed_users WHERE user_id = ?", (user_id,)
        ).fetchone()
    return row is not None


def _owns_email(user_id: int, email_id: str) -> bool:
    """Admins can access all mailboxes; normal users can only access their own."""
    if is_admin(user_id):
        return True
    data = temp_emails.get(email_id)
    if data and data.get("created_by") == user_id:
        return True
    with get_db(track=False) as conn:
        row = conn.execute(
            "SELECT created_by FROM emails WHERE email_id = ?", (email_id,)
        ).fetchone()
    return bool(row and row["created_by"] == user_id)


def db_allow_user(user_id: int, allowed_by: int):
    now = now_ist()
    with get_db() as conn:
        conn.execute("""
            INSERT OR IGNORE INTO allowed_users (user_id, allowed_by, allowed_at)
            VALUES (?, ?, ?)
        """, (user_id, allowed_by, now))


def db_revoke_user(user_id: int):
    with get_db() as conn:
        conn.execute("DELETE FROM allowed_users WHERE user_id = ?", (user_id,))


def db_get_allowed_users():
    with get_db() as conn:
        return conn.execute("""
            SELECT au.user_id, au.allowed_by, au.allowed_at,
                   u.username, u.full_name
            FROM allowed_users au
            LEFT JOIN users u ON u.user_id = au.user_id
            ORDER BY au.allowed_at
        """).fetchall()


# ── User helpers ──────────────────────────────────────────────

def upsert_user(user_id: int, username: str = None, full_name: str = None):
    now = now_ist()
    changed = True
    # track=False: a plain "last_active" bump on every message must NOT trigger a
    # GitHub backup. Only new users / changed names do.
    with get_db(track=False) as conn:
        row = conn.execute(
            "SELECT username, full_name FROM users WHERE user_id = ?", (user_id,)
        ).fetchone()
        if row is not None:
            changed = (row["username"] != username) or (row["full_name"] != full_name)
        conn.execute("""
            INSERT INTO users (user_id, username, full_name, first_seen, last_active)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                username    = excluded.username,
                full_name   = excluded.full_name,
                last_active = excluded.last_active
        """, (user_id, username, full_name, now, now))
    if changed:
        hosting.mark_dirty()


# ── Ban helpers ──────────────────────────────────────────────
def is_banned(user_id: int) -> bool:
    with get_db() as conn:
        row = conn.execute(
            "SELECT 1 FROM banned_users WHERE user_id = ?", (user_id,)
        ).fetchone()
    return row is not None


def db_ban_user(user_id: int, by: int, reason: str = None):
    now = now_ist()
    with get_db() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO banned_users (user_id, banned_by, banned_at, reason) "
            "VALUES (?, ?, ?, ?)", (user_id, by, now, reason))


def db_unban_user(user_id: int) -> bool:
    with get_db() as conn:
        cur = conn.execute("DELETE FROM banned_users WHERE user_id = ?", (user_id,))
        return cur.rowcount > 0


def db_get_banned():
    with get_db() as conn:
        return conn.execute(
            "SELECT user_id, banned_by, banned_at, reason FROM banned_users "
            "ORDER BY banned_at DESC").fetchall()


# ── Force-join helpers ───────────────────────────────────────
def db_add_channel(chat_id: str, title: str, invite_link: str, by: int):
    now = now_ist()
    with get_db() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO force_join "
            "(chat_id, title, invite_link, added_by, added_at, active) "
            "VALUES (?, ?, ?, ?, ?, 1)",
            (str(chat_id), title, invite_link, by, now))


def db_remove_channel(chat_id: str) -> bool:
    with get_db() as conn:
        cur = conn.execute("DELETE FROM force_join WHERE chat_id = ?", (str(chat_id),))
        return cur.rowcount > 0


def db_get_channels(active_only=True):
    with get_db() as conn:
        q = "SELECT chat_id, title, invite_link, active FROM force_join"
        if active_only:
            q += " WHERE active = 1"
        q += " ORDER BY id"
        return conn.execute(q).fetchall()


async def check_force_join(bot, user_id: int):
    """Return list of channels the user has NOT joined."""
    chans = db_get_channels()
    if not chans or is_admin(user_id):
        return []
    missing = []
    for chat_id, title, link, _active in chans:
        try:
            member = await bot.get_chat_member(chat_id, user_id)
            status = getattr(member, "status", None)
            status = getattr(status, "value", status)
            status = str(status).lower()
            if status in ("left", "kicked", "banned"):
                missing.append((chat_id, title, link))
        except Exception as e:
            print(f"force-join check {chat_id}: {e}")
            missing.append((chat_id, title, link))
    return missing


def force_join_keyboard(missing):
    rows = []
    for _cid, title, link in missing:
        if link:
            rows.append([B(f"Join {title}"[:28], url=link, icon="link", style=PRIMARY)])
    rows.append([B("Verify", cb="verifyjoin", icon="check", style=SUCCESS)])
    return InlineKeyboardMarkup(rows)


def force_join_text(missing) -> str:
    return (
        "🔒 <b>Join Required</b>\n\n"
        "Bot use karne ke liye pehle in channels ko join karein:\n\n"
        + "\n".join(f"• <b>{esc(t)}</b>" for _c, t, _l in missing)
        + "\n\n✅ Join karne ke baad <b>Verify</b> dabayein."
    )


def db_get_all_users():
    with get_db() as conn:
        return conn.execute(
            "SELECT * FROM users ORDER BY first_seen DESC"
        ).fetchall()


# ── Email helpers ─────────────────────────────────────────────

def db_save_email(email_id, email, token, password, created, created_by,
                  provider="mailtm", meta=None):
    with get_db() as conn:
        conn.execute("""
            INSERT OR REPLACE INTO emails
                (email_id, email, token, password, created, created_by, active, provider, meta)
            VALUES (?, ?, ?, ?, ?, ?, 1, ?, ?)
        """, (email_id, email, token, password, created, created_by,
              provider, json.dumps(meta or {})))


def db_delete_email(email_id):
    with get_db() as conn:
        conn.execute("UPDATE emails SET active = 0 WHERE email_id = ?", (email_id,))


def db_delete_all_emails():
    with get_db() as conn:
        conn.execute("UPDATE emails SET active = 0")


def db_load_active_emails():
    with get_db() as conn:
        rows = conn.execute("SELECT * FROM emails WHERE active = 1").fetchall()
    result = {}
    for row in rows:
        try:
            meta = json.loads(row["meta"]) if row["meta"] else {}
        except Exception:
            meta = {}
        result[row["email_id"]] = {
            "email":      row["email"],
            "token":      row["token"],
            "password":   row["password"],
            "created":    row["created"],
            "created_by": row["created_by"],
            "provider":   row["provider"] or "mailtm",
            "meta":       meta,
        }
    return result


# ── Message helpers ───────────────────────────────────────────

def db_save_message(email_id, msg_id, from_addr, subject, body, otp, links, received_at, raw_html=""):
    with get_db() as conn:
        try:
            conn.execute("""
                INSERT INTO received_messages
                    (email_id, msg_id, from_addr, subject, body, otp, links, received_at, raw_html)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (email_id, msg_id, from_addr, subject, body, otp, json.dumps(links), received_at, raw_html))
        except sqlite3.IntegrityError:
            pass


def db_get_messages_for_email(email_id):
    with get_db() as conn:
        return conn.execute(
            "SELECT * FROM received_messages WHERE email_id = ? ORDER BY received_at DESC",
            (email_id,)
        ).fetchall()


# ==================== UTILITY FUNCTIONS ====================

def generate_random_string(length=10):
    return ''.join(random.choices(string.ascii_lowercase + string.digits, k=length))


# ── mail.tm HTTP layer (retry + rate-limit handling) ────────
_API_BASE = "https://api.mail.tm"
_BOT_DOMAIN_CACHE = {"domain": None, "at": 0}
_BOT_DOMAIN_TTL = 6 * 3600  # 6 hours


class MailTmRateLimited(Exception):
    """Raised when mail.tm answers 429 Too Many Requests."""


def _request(method, path, *, retries=3, **kwargs):
    """
    HTTP call to mail.tm with exponential backoff on 429 / network errors.
    Raises MailTmRateLimited if still limited after all retries.
    Returns the Response object.
    """
    kwargs.setdefault("timeout", 20)
    last_exc = None
    for attempt in range(retries):
        try:
            resp = requests.request(method, f"{_API_BASE}{path}", **kwargs)
            if resp.status_code == 429:
                if attempt == retries - 1:
                    raise MailTmRateLimited()
                # honour Retry-After when mail.tm sends it
                try:
                    wait = float(resp.headers.get("Retry-After") or 0) or 2 * (attempt + 1)
                except Exception:
                    wait = 2 * (attempt + 1)
                wait = min(wait, 10)
                print(f"mail.tm 429 on {path} — retry in {wait:.0f}s")
                time.sleep(wait)
                continue
            return resp
        except MailTmRateLimited:
            raise
        except Exception as e:
            last_exc = e
            print(f"mail.tm network error on {path}: {e}")
            if attempt == retries - 1:
                raise
            time.sleep(1.5 * (attempt + 1))
    if last_exc:
        raise last_exc
    raise MailTmRateLimited()


def get_domain(force=False):
    """
    Return the first active mail.tm domain.
    Cached for 6h so /create doesn't waste a request (and hit 429).
    """
    now = time.time()
    if not force and _BOT_DOMAIN_CACHE["domain"] and now - _BOT_DOMAIN_CACHE["at"] < _BOT_DOMAIN_TTL:
        return _BOT_DOMAIN_CACHE["domain"]

    resp = _request("GET", "/domains")
    if resp.status_code == 200:
        members = resp.json().get("hydra:member") or []
        if members:
            _BOT_DOMAIN_CACHE["domain"] = members[0]["domain"]
            _BOT_DOMAIN_CACHE["at"] = now
            return _BOT_DOMAIN_CACHE["domain"]
    return _BOT_DOMAIN_CACHE["domain"]  # stale value is better than nothing


def sanitize_prefix(raw):
    """mail.tm only accepts lowercase letters/digits. Strip everything else."""
    if not raw:
        return ""
    # if the user typed a full address, keep only the local part
    raw = raw.strip().lower()
    if "@" in raw:
        raw = raw.split("@", 1)[0]
    return re.sub(r"[^a-z0-9]", "", raw)


def create_temp_email(custom_prefix=None):
    """
    Create a temp mailbox.
    custom_prefix=None -> random address
    custom_prefix="ubaid" -> ubaid@domain (raises ValueError if invalid/taken)
    """
    try:
        domain = get_domain()
    except MailTmRateLimited:
        raise ValueError("mail.tm abhi rate-limit kar raha hai (429). "
                         "Thoda 30–60 second ruk kar dobara try karein.")
    except Exception as e:
        print(f"Domain fetch failed: {e}")
        raise ValueError("mail.tm se connect nahi ho paya (network/timeout). Try again.")

    if not domain:
        raise ValueError("mail.tm domain list nahi de raha. Thodi der baad try karein.")

    if custom_prefix:
        prefix = sanitize_prefix(custom_prefix)
        if len(prefix) < 3:
            raise ValueError("Username kam se kam 3 letters/digits ka hona chahiye (sirf a-z, 0-9).")
        if len(prefix) > 24:
            raise ValueError("Username 24 characters se zyada nahi ho sakta.")
        email = f"{prefix}@{domain}"
    else:
        email = f"{generate_random_string(12)}@{domain}"

    password = f"Temp@{generate_random_string(8)}"
    try:
        resp = _request("POST", "/accounts",
                        json={"address": email, "password": password})
    except MailTmRateLimited:
        raise ValueError("mail.tm rate-limit (429) — 30–60 second baad dobara try karein.")
    except Exception as e:
        print(f"Account create error: {e}")
        raise ValueError("Network issue — mail.tm se connect nahi ho paya. Try again.")

    if resp.status_code == 201:
        try:
            tok = _request("POST", "/token",
                           json={"address": email, "password": password})
        except MailTmRateLimited:
            raise ValueError("Account ban gaya par token rate-limited. "
                             f"Email: <code>{email}</code> — thodi der baad /create se retry karein.")
        except Exception as e:
            print(f"Token error: {e}")
            raise ValueError("Account bana par login token nahi mila. Try again.")
        if tok.status_code == 200:
            return email, tok.json().get("token"), password
        raise ValueError("Account bana par login token nahi mila. Try again.")

    if resp.status_code == 422:
        try:
            msg = resp.json()["violations"][0]["message"]
        except Exception:
            msg = "Ye address available nahi hai."
        low = msg.lower()
        if "already" in low or "used" in low or "exists" in low:
            raise ValueError(f"<code>{email}</code> pehle se kisi ne le liya hai — koi aur naam try karein.")
        raise ValueError(f"Invalid username: {msg}")

    raise ValueError(f"mail.tm error (HTTP {resp.status_code}). Try again.")


def create_mailbox(custom=None, provider=None, domain=None):
    """
    Create a temp mailbox through the multi-provider layer.
    custom can be "name", "name@domain", or None for random.
    domain forces a specific domain (used by the domain picker).
    Returns a mailbox dict: email, provider, token, password, meta.
    """
    name, dom = None, domain
    if custom:
        custom = custom.strip()
        if "@" in custom:
            name, dom = custom.split("@", 1)
        else:
            name = custom
    try:
        return create(provider=provider, name=name, domain=dom)
    except RateLimited:
        raise ValueError("Server abhi busy hai. "
                         "Thoda 30–60 second ruk kar dobara try karein.")
    except ProviderError as e:
        raise ValueError(str(e))
    except Exception as e:
        print(f"create_mailbox error: {e}")
        raise ValueError("Mailbox create nahi hui — network/provider issue. Try again.")


def check_messages(token, retries=2):
    """
    Return list of message headers.
    Returns None when mail.tm is rate-limiting (so callers can back off).
    """
    try:
        resp = _request("GET", "/messages", retries=retries,
                        headers={'Authorization': f'Bearer {token}'})
        if resp.status_code == 200:
            return resp.json().get('hydra:member', [])
        if resp.status_code == 401:
            print("Token expired/invalid for a mailbox.")
            return []
    except MailTmRateLimited:
        return None
    except Exception as e:
        print(f"Check messages error: {e}")
    return []


def get_message(token, msg_id):
    try:
        resp = _request("GET", f"/messages/{msg_id}", retries=2,
                        headers={'Authorization': f'Bearer {token}'})
        if resp.status_code == 200:
            return resp.json()
    except MailTmRateLimited:
        return None
    except Exception as e:
        print(f"Get message error: {e}")
    return None


_ANCHOR_TAG_RE = re.compile(
    r'<a\b[^>]*?\bhref\s*=\s*["\'](https?://[^"\'<>\s]+)["\'][^>]*>(.*?)</a>',
    re.IGNORECASE | re.DOTALL,
)


def _preserve_anchor_tag(match):
    raw_url = unescape(match.group(1)).strip()
    inner_html = match.group(2) or ""
    label = re.sub(r"<[^>]+>", " ", unescape(inner_html))
    label = re.sub(r"\s+", " ", label).strip()
    if not label:
        return f" {raw_url} "
    if label.lower().startswith(("http://", "https://")):
        return f" {raw_url} "
    try:
        parsed = urlparse(raw_url)
        host = (parsed.netloc or "").lower()
        path = (parsed.path or "").lower()
    except Exception:
        return f" {label} "
    if not host or _ASSET_EXT_RE.search(path) or _NOISE_URL_RE.search(raw_url):
        return f" {label} "
    safe_label = label.replace("[[", "[").replace("]]", "]").replace("|", " - ")
    return f" [[LINK:{raw_url}|{safe_label}]] "


def clean_text(text):
    if not text or not isinstance(text, str):
        return ""
    text = unescape(text)
    text = re.sub(r'<style[^>]*>.*?</style>', '', text, flags=re.DOTALL)
    text = re.sub(r'<script[^>]*>.*?</script>', '', text, flags=re.DOTALL)
    text = _ANCHOR_TAG_RE.sub(_preserve_anchor_tag, text)
    text = re.sub(r'<br\s*/?>', '\n', text, flags=re.IGNORECASE)
    text = re.sub(r'</p>', '\n', text, flags=re.IGNORECASE)
    text = re.sub(r'<[^>]+>', ' ', text)
    text = re.sub(r'[ \t]+', ' ', text)
    text = re.sub(r'\n{3,}', '\n\n', text)
    return text.strip()


def extract_otp(text):
    if not text:
        return None
    match = re.search(r'\b\d{6}\b', text)
    return match.group() if match else None


from urllib.parse import urlparse

_ASSET_EXT_RE = re.compile(
    r"\.(?:png|jpe?g|gif|webp|svg|ico|bmp|css|js|mjs|woff2?|ttf|eot|otf|mp4|webm|mp3|wav|pdf|zip)(?:$|\?)",
    re.I,
)
_NOISE_URL_RE = re.compile(
    r"(?:unsubscribe|optout|opt-out|manage-preferences|email-preferences|tracking|pixel|beacon|"
    r"open\.php|click\.php|fonts\.googleapis\.com|fonts\.gstatic\.com|w3\.org|schema\.org)",
    re.I,
)


def extract_links(text):
    if not text:
        return []
    urls = re.findall(r'https?://[^\s\)\]\'\"<>]+', unescape(text))
    seen, unique = set(), []
    for url in urls:
        url = url.rstrip(".,;:")
        if url not in seen:
            seen.add(url)
            unique.append(url)
    return unique


def filter_useful_links(links):
    """Keep only high-signal action/verification links for buttons (drop pixels, assets, noise)."""
    useful, seen = [], set()
    for url in links or []:
        try:
            parsed = urlparse(url)
            host = (parsed.netloc or "").lower()
            path = (parsed.path or "").lower()
        except Exception:
            continue
        if not host:
            continue
        if _ASSET_EXT_RE.search(path) or _NOISE_URL_RE.search(url):
            continue
        norm = f"{host}{path}"
        if norm in seen:
            continue
        seen.add(norm)
        useful.append(url)
    return useful


def _link_label(url: str) -> str:
    try:
        host = urlparse(url).netloc.lower()
        if host.startswith("www."):
            host = host[4:]
        return f"Open {host}"[:32] if host else "Open Link"
    except Exception:
        return "Open Link"


_LINK_TOKEN_RE = re.compile(
    r'\[\[LINK:(https?://[^|\]\s]+)\|([^\]]+)\]\]|(https?://[^\s\)\]\'\"<>]+)'
)


def format_body_with_links(body: str) -> str:
    """Escape HTML in email body while rendering preserved anchors & URLs as clickable blue links."""
    if not body:
        return "(No body content)"
    parts = []
    last = 0
    for m in _LINK_TOKEN_RE.finditer(body):
        parts.append(esc(body[last:m.start()]))
        if m.group(1) and m.group(2):
            safe_href = _escape(m.group(1), quote=True)
            parts.append(f'<a href="{safe_href}">{esc(m.group(2))}</a>')
        else:
            raw_url = m.group(3)
            trail = ""
            while raw_url and raw_url[-1] in ".,;:!?":
                trail = raw_url[-1] + trail
                raw_url = raw_url[:-1]
            safe_href = _escape(raw_url, quote=True)
            parts.append(f'<a href="{safe_href}">{esc(raw_url)}</a>{esc(trail)}')
        last = m.end()
    parts.append(esc(body[last:]))
    return "".join(parts)


def build_link_buttons(links):
    filtered = filter_useful_links(links)
    if not filtered:
        return None
    return InlineKeyboardMarkup(
        [[B(_link_label(url), url=url, icon="link", style=PRIMARY)] for url in filtered[:5]]
    )


def build_message_keyboard(links, mid: int, email_id: str, include_nav: bool = True):
    rows = []
    for url in filter_useful_links(links)[:4]:
        rows.append([B(_link_label(url), url=url, icon="link", style=PRIMARY)])
    rows.append([
        B("Save .txt", cb=f"txt:{mid}", icon="doc", style=PRIMARY),
        B("Full HTML", cb=f"html:{mid}", icon="globe", style=PRIMARY),
    ])
    if include_nav:
        rows.append([
            B("Back to Inbox", cb=f"mail:{email_id}", icon="inbox", style=SUCCESS),
            B("Delete", cb=f"del:{email_id}", icon="cross", style=DANGER),
        ])
    return InlineKeyboardMarkup(rows)


def build_email_txt(from_addr, subject, received_at, body, links):
    if body:
        body = re.sub(r'\[\[LINK:(https?://[^|\]\s]+)\|([^\]]+)\]\]', r'\2 (\1)', body)
    lines = [
        "=" * 60, "  TEMP MAIL - INCOMING EMAIL", "=" * 60,
        f"From    : {from_addr}",
        f"Subject : {subject}",
        f"Received: {received_at}",
        "=" * 60, "", "--- EMAIL BODY ---", "",
        body if body else "(No body content)", "",
    ]
    if links:
        lines += ["=" * 60, "--- LINKS FOUND IN EMAIL ---", ""]
        for i, url in enumerate(links, 1):
            lines.append(f"[{i}] {url}")
        lines.append("")
    lines.append("=" * 60)
    return "\n".join(lines)


def find_email_id_by_email(email_addr):
    for eid, data in temp_emails.items():
        if data["email"] == email_addr:
            return eid
    return None


# ==================== EMAIL MONITOR ====================

async def monitor_email(email, token, bot, chat_id, provider="mailtm", meta=None):
    # stagger so multiple mailboxes don't hit the API at the same moment
    await asyncio.sleep(random.uniform(0, 6))
    seen_ids = set()
    email_id = find_email_id_by_email(email)
    mailbox = {"email": email, "token": token, "provider": provider, "meta": meta or {}}

    if email_id:
        for row in db_get_messages_for_email(email_id):
            seen_ids.add(row["msg_id"])

    while True:
        if email_id and email_id not in temp_emails:
            print(f"Stopping monitor for {email} (deleted)")
            break

        try:
            messages = await asyncio.to_thread(fetch_messages, mailbox)
            if messages is None:
                # rate limited — back off hard so we don't keep hammering
                print(f"Rate limited while monitoring {email} — sleeping 45s")
                await asyncio.sleep(45)
                continue

            for msg in messages:
                msg_id = msg.get('id')
                if not msg_id or msg_id in seen_ids:
                    continue

                content = await asyncio.to_thread(fetch_message, mailbox, msg_id)
                if not content:
                    continue

                seen_ids.add(msg_id)
                subject     = content.get('subject') or 'No Subject'
                from_addr   = content.get('from') or 'Unknown'
                if isinstance(from_addr, dict):
                    from_addr = from_addr.get('address', 'Unknown')
                received_at = to_ist(content.get('created_at'))

                raw_html = content.get('html') or ''
                raw_body = raw_html or content.get('text') or ''

                body  = clean_text(raw_body)
                otp   = extract_otp(body) or extract_otp(subject)
                links = extract_links(raw_body)

                db_row_id = None
                if email_id:
                    db_save_message(email_id, msg_id, from_addr, subject, body, otp, links, received_at, raw_html)
                    with get_db(track=False) as conn:
                        r_id = conn.execute(
                            "SELECT id FROM received_messages WHERE msg_id = ?", (msg_id,)
                        ).fetchone()
                        if r_id:
                            db_row_id = r_id["id"]

                header = (
                    f"📨 <b>New Email Received</b>\n\n"
                    f"📬 <b>To:</b> <code>{esc(email)}</code>\n"
                    f"👤 <b>From:</b> {md_escape(from_addr, 70)}\n"
                    f"📌 <b>Subject:</b> {md_escape(subject, 100)}\n"
                    f"🕒 <b>Time:</b> {esc(received_at)}\n"
                )
                if otp:
                    header += f"🔐 <b>OTP Code:</b> <code>{esc(otp)}</code>\n"
                header += "\n──────────────\n"

                formatted_body = format_body_with_links(body)
                reply_markup = (
                    build_message_keyboard(links, db_row_id, email_id, include_nav=True)
                    if db_row_id else build_link_buttons(links)
                )

                full_msg = header + formatted_body
                if len(full_msg) <= 3900:
                    await bot.send_message(
                        chat_id=chat_id, text=full_msg,
                        parse_mode='HTML', reply_markup=reply_markup
                    )
                else:
                    await bot.send_message(chat_id=chat_id, text=header.rstrip(), parse_mode='HTML')
                    plain_chunks = [body[i:i + 3400] for i in range(0, len(body), 3400)]
                    for idx, ch in enumerate(plain_chunks):
                        is_last = idx == len(plain_chunks) - 1
                        prefix = f"<b>Part {idx + 1}/{len(plain_chunks)}</b>\n" if len(plain_chunks) > 1 else ""
                        await bot.send_message(
                            chat_id=chat_id,
                            text=prefix + format_body_with_links(ch),
                            parse_mode='HTML',
                            reply_markup=reply_markup if is_last else None,
                        )

            await asyncio.sleep(12)

        except Exception as e:
            print(f"Monitor error: {e}")
            await asyncio.sleep(15)


# ==================== ACCESS GUARD ====================

def unauthorized_text():
    return (
        "🚫 <b>Access Denied</b>\n\n"
        "You are not authorised to use this bot.\n"
        "Contact an admin to get access."
    )


# ==================== INLINE BUTTON MENU ====================

# Commands that need an argument -> we ask the user for it
PENDING = {}          # user_id -> ("delete" | "history" | "allow" | "revoke")
PENDING_PROMPT = {}   # user_id -> message_id of the prompt (so we can clean it up)
# Broadcast ka dedicated state: user_id -> prompt message_id.
# Sirf us prompt ke BAAD aane wala message hi broadcast content maana jayega,
# isliye button dabane wala text khud broadcast nahi ho jata.
PENDING_BROADCAST = {}
PENDING_DOMAIN = {}   # user_id -> domain chosen in the create flow

ASK_TEXT = {
    "delete":     ("🗑 <b>Delete Mailbox</b>\n\nSend the <b>Mailbox ID</b> you want to delete.\n"
                   "Example: <code>a1b2c3d4</code>\n\nTip: Use /list to view your active IDs."),
    "history":    ("📜 <b>Mailbox History</b>\n\nSend the <b>Mailbox ID</b> whose messages you want to view.\n"
                   "Example: <code>a1b2c3d4</code>"),
    "custom":     ("✏️ <b>Custom Email</b>\n\nSend your desired username — a domain will be assigned automatically.\n"
                   "Example: <code>alexsmith</code>\n"
                   "Or send a full address: <code>alexsmith@bwmyga.com</code>\n\n"
                   "Rules: 3–24 characters (a–z, 0–9, dot, dash, underscore).\n"
                   "Use /domain to view all available domains."),
    "allow":      ("✅ <b>Allow User</b>\n\nSend the <b>Telegram User ID</b> to grant access.\n"
                   "Example: <code>123456789</code>"),
    "revoke":     ("⛔ <b>Revoke User</b>\n\nSend the <b>Telegram User ID</b> to remove access.\n"
                   "Example: <code>123456789</code>"),
    "broadcast":  ("📢 <b>Broadcast</b>\n\nSend the message you want to deliver to all users.\n"
                   "HTML formatting and media are supported."),
    "ban":        "🚫 <b>Ban User</b>\n\nSend the Telegram User ID to ban.",
    "unban":      "✅ <b>Unban User</b>\n\nSend the Telegram User ID to unban.",
    "addchannel": ("🔗 <b>Add Force-Join Channel</b>\n\nSend the channel <code>@username</code> or <code>-100...</code> ID.\n"
                   "<i>Make sure the bot is an admin in that channel first.</i>"),
}


def build_main_keyboard(user_id: int) -> InlineKeyboardMarkup:
    """Focused inline menu with prominent actions only (secondary commands live in the left Menu)."""
    rows = [
        [B("Generate Email", cb="cmd:create", icon="rocket", style=SUCCESS),
         B("Inbox", cb="cmd:inboxcheck", icon="inbox", style=PRIMARY)],
        [B("Custom Email", cb="ask:custom", icon="gear", style=PRIMARY),
         B("My Mailboxes", cb="cmd:list", icon="mail", style=PRIMARY)],
        [B("My Stats", cb="cmd:stats", icon="stats", style=PRIMARY),
         B("Help", cb="cmd:help", icon="info", style=PRIMARY)],
    ]
    if is_admin(user_id):
        rows.append([B("Admin Panel", cb="cmd:adminpanel", icon="crown", style=DANGER)])
    return InlineKeyboardMarkup(rows)


# ─────────────────────────────────────────────────────────────
#  REPLY KEYBOARD (prominent everyday commands below chat)
# ─────────────────────────────────────────────────────────────
def build_reply_keyboard(user_id: int):
    """Accessible bottom keyboard with prominent actions."""
    rows = [
        [R("Generate Email", "rocket", SUCCESS), R("Inbox",        "inbox", PRIMARY)],
        [R("Custom Email",   "gear",   PRIMARY), R("My Mailboxes", "mail",  PRIMARY)],
        [R("My Stats",       "stats",  PRIMARY), R("Help",         "info",  PRIMARY)],
    ]
    if is_admin(user_id):
        rows.append([R("Admin Panel", "crown", DANGER)])
    return ReplyKeyboardMarkup(rows, resize_keyboard=True,
                               is_persistent=True, selective=False)


# label -> ("cmd" | "ask" | "home", value)
KEYBOARD_ACTIONS = {
    "Generate Email": ("cmd", "create"),
    "Create Email":   ("cmd", "create"),
    "Custom Email":   ("ask", "custom"),
    "Inbox":          ("cmd", "inboxcheck"),
    "Inbox Check":    ("cmd", "inboxcheck"),
    "My Mailboxes":   ("cmd", "list"),
    "My Emails":      ("cmd", "list"),
    "Domains":        ("cmd", "domain"),
    "Delete Email":   ("ask", "delete"),
    "Delete All":     ("cmd", "delall"),
    "History":        ("ask", "history"),
    "My Stats":       ("cmd", "stats"),
    "Stats":          ("cmd", "stats"),
    "Broadcast":      ("ask", "broadcast"),
    "Ban User":       ("ask", "ban"),
    "Unban User":     ("ask", "unban"),
    "Banned List":    ("cmd", "banned"),
    "Add Channel":    ("ask", "addchannel"),
    "Channels":       ("cmd", "channels"),
    "Allowed Users":  ("cmd", "allowed"),
    "Logs":           ("cmd", "logs"),
    "Allow User":     ("ask", "allow"),
    "Revoke User":    ("ask", "revoke"),
    "Admins":         ("cmd", "admins"),
    "Admin Panel":    ("cmd", "adminpanel"),
    "Copy ID":        ("cmd", "copyid"),
    "Help":           ("cmd", "help"),
    "Ping":           ("cmd", "ping"),
    "My Info":        ("cmd", "myinfo"),
    "About":          ("cmd", "about"),
    "Backup DB":      ("cmd", "exportdb"),
    "Import DB":      ("cmd", "importdb"),
    "DB Info":        ("cmd", "dbinfo"),
    "Refresh Menu":   ("home", None),
    "Close Menu":     ("close", None),
}


def _norm_label(text: str) -> str:
    """Strip emoji/spaces so 'Create Email' bhi match ho jaye."""
    t = (text or "").strip()
    t = re.sub(r"[\U0001F000-\U0001FAFF\u2600-\u27BF\u2B00-\u2BFF\uFE0F\u200D]", "", t)
    return re.sub(r"\s+", " ", t).strip().lower()


_KEYBOARD_NORM = {_norm_label(k): v for k, v in KEYBOARD_ACTIONS.items()}


async def handle_keyboard_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    """If text matches a keyboard button, run that action. True = handled."""
    text = (update.message.text or "").strip()
    action = _KEYBOARD_NORM.get(_norm_label(text))
    if not action:
        return False

    kind, value = action
    user = update.effective_user
    upsert_user(user.id, user.username, user.full_name)

    if kind == "home":
        PENDING.pop(user.id, None)
        await update.message.reply_text(
            menu_text(user.id), parse_mode='HTML',
            reply_markup=build_main_keyboard(user.id),
        )
        return True

    if kind == "close":
        PENDING.pop(user.id, None)
        await update.message.reply_text(
            "\U0001F44B Keyboard band. /start se wapas kholein.",
            parse_mode='HTML',
            reply_markup=ReplyKeyboardMarkup([["/start"]], resize_keyboard=True))
        return True

    if kind == "ask":
        PENDING[user.id] = value
        prompt = ASK_TEXT.get(value, "Send value:")
        msg = await update.message.reply_text(prompt, parse_mode='HTML')
        PENDING_PROMPT[user.id] = getattr(msg, "message_id", None)
        return True

    fn = COMMAND_MAP.get(value)
    func = globals().get(fn) if fn else None
    if not func:
        return False
    context.args = []
    try:
        await func(update, context)
    except Exception as e:
        await update.message.reply_text(f"❌ Error: {esc(e)}", parse_mode='HTML')
    return True


def _te(eid: str, uni: str) -> str:
    """Raw premium emoji tag (no dict lookup needed)."""
    return '<tg-emoji emoji-id="' + str(eid) + '">' + uni + '</tg-emoji>'


def menu_text(user_id: int) -> str:
    """Clean, refined start/menu card with clickable commands and minimal emojis."""
    lines = [
        "📧 <b>TEMP MAIL BOT</b>",
        "<i>Disposable inboxes with instant OTP &amp; link detection.</i>",
        "──────────────────",
        "",
        "⚡ <b>Quick Commands</b>",
        "• /create — Generate a temp email",
        "• /inbox — Check your latest inbox",
        "• /list — View your active mailboxes",
        "• /domain — Browse available domains",
        "• /history — View saved messages",
        "• /delete — Delete a mailbox",
        "• /delall — Delete all your mailboxes",
        "• /stats — View usage statistics",
        "• /help — Full command guide",
    ]
    if is_admin(user_id):
        lines += [
            "",
            "👑 <b>Admin Controls</b>",
            "• /admin — Open Admin Panel",
            "• /broadcast • /ban • /unban • /banned",
            "• /allow • /revoke • /allowed • /logs",
            "• /addchannel • /channels • /dbinfo • /backup",
        ]
    lines += [
        "",
        "💡 <i>Tap any command above, use the bottom keyboard, or open the Menu button.</i>",
    ]
    return "\n".join(lines)


def back_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [[B("Back to Menu", cb="home", icon="wave", style=PRIMARY)]]
    )


# ==================== PER-EMAIL INBOX VIEW ====================

def md_escape(text, limit=None):
    """Escape HTML special chars so subjects/addresses never break the message."""
    if not text:
        return "—"
    text = str(text)
    if limit and len(text) > limit:
        text = text[:limit - 1] + "…"
    return esc(text)


def db_get_message_by_id(mid):
    with get_db() as conn:
        return conn.execute(
            "SELECT * FROM received_messages WHERE id = ?", (mid,)
        ).fetchone()


def email_card_text(email_id, data):
    """Clean inbox overview with message summary."""
    rows = db_get_messages_for_email(email_id)
    total = len(rows)
    latest_otp = next((r["otp"] for r in rows if r["otp"]), None)

    lines = [
        "📥 <b>Mailbox Inbox</b>",
        f"📧 <code>{esc(data.get('email', '—'))}</code>",
        "──────────────────",
        f"🆔 <b>ID:</b> <code>{esc(email_id)}</code>",
        f"🕒 <b>Created:</b> {esc(str(data.get('created', '—'))[:16])}",
        f"📨 <b>Messages:</b> {total}",
        f"🔐 <b>Latest OTP:</b> <code>{esc(latest_otp)}</code>" if latest_otp else "🔐 <b>Latest OTP:</b> <i>None yet</i>",
    ]
    if rows:
        lines.append("")
        lines.append("<b>Recent Messages:</b>")
        for i, r in enumerate(rows[:8], 1):
            subj = r["subject"] or "No Subject"
            if len(subj) > 42:
                subj = subj[:41] + "…"
            otp_tag = f" [OTP: <code>{esc(r['otp'])}</code>]" if r["otp"] else ""
            lines.append(f"{i}. <b>{esc(subj)}</b>{otp_tag}")
        if total > 8:
            lines.append(f"<i>Showing latest 8 of {total} messages.</i>")
    else:
        lines.append("")
        lines.append("📭 <i>No emails received yet. Use this address on any site and tap Refresh.</i>")

    return "\n".join(lines)


def email_card_keyboard(email_id):
    rows = db_get_messages_for_email(email_id)
    kb = []
    for i, r in enumerate(rows[:5], 1):
        label = f"{i}. {r['subject'] or 'No Subject'}"
        if len(label) > 46:
            label = label[:45] + "…"
        kb.append([B(label, cb=f"msg:{r['id']}", icon="mail", style=PRIMARY)])

    kb.append([
        B("Refresh", cb=f"mail:{email_id}", icon="refresh", style=SUCCESS),
        B("Live OTP", cb=f"otp:{email_id}", icon="bolt", style=PRIMARY),
    ])
    kb.append([
        B("Delete", cb=f"del:{email_id}", icon="cross", style=DANGER),
        B("My Mailboxes", cb="cmd:list", icon="inbox", style=PRIMARY),
    ])
    return InlineKeyboardMarkup(kb)


INBOX_LAST_MSG = {}  # (chat_id, email_id) -> last inbox card message_id


async def show_email_card(chat_id, email_id, bot, edit_message_id=None):
    data = temp_emails.get(email_id)
    if not data or not _owns_email(chat_id, email_id):
        await bot.send_message(
            chat_id=chat_id,
            text="❌ Mailbox not found or access denied.",
            parse_mode='HTML', reply_markup=back_keyboard(),
        )
        return
    text = email_card_text(email_id, data)
    kb = email_card_keyboard(email_id)

    # Delete the previous inbox card message (vaporize animation) so refreshes never stack
    to_delete = set()
    if edit_message_id:
        to_delete.add(edit_message_id)
    prev_id = INBOX_LAST_MSG.pop((chat_id, email_id), None)
    if prev_id:
        to_delete.add(prev_id)
    for mid_del in to_delete:
        try:
            await bot.delete_message(chat_id, mid_del)
        except Exception:
            pass

    sent = await bot.send_message(chat_id=chat_id, text=text, parse_mode='HTML', reply_markup=kb)
    if getattr(sent, "message_id", None):
        INBOX_LAST_MSG[(chat_id, email_id)] = sent.message_id


def _live_otp_lookup(mailbox, limit=8):
    """Blocking: check the provider live and return (otp, subject, from, received_at)."""
    try:
        msgs = fetch_messages(mailbox) or []
        for m in msgs[:limit]:
            content = fetch_message(mailbox, m.get("id"))
            if not content:
                continue
            subject = content.get("subject") or ""
            raw = content.get("html") or content.get("text") or ""
            body = clean_text(raw)
            otp = extract_otp(body) or extract_otp(subject)
            if otp:
                frm = content.get("from") or "Unknown"
                if isinstance(frm, dict):
                    frm = frm.get("address", "Unknown")
                return otp, subject, frm, to_ist(content.get("created_at", ""))
    except Exception as e:
        print(f"Live OTP error: {e}")
    return None, None, None, None


async def show_live_otp(chat_id, email_id, bot, edit_message_id=None):
    data = temp_emails.get(email_id)
    if not data or not _owns_email(chat_id, email_id):
        await bot.send_message(chat_id=chat_id, text="❌ Mailbox not found.", parse_mode='HTML', reply_markup=back_keyboard())
        return

    otp, subject, frm, when = await asyncio.to_thread(
        _live_otp_lookup,
        {"email": data["email"], "token": data.get("token", ""),
         "provider": data.get("provider", "mailtm"), "meta": data.get("meta", {})})

    if otp:
        text = (
            f"🔑 <b>Latest OTP</b>\n\n"
            f"📧 <code>{esc(data['email'])}</code>\n"
            f"🔐 <code>{esc(otp)}</code>\n\n"
            f"📌 {md_escape(subject, 60)}\n"
            f"👤 {md_escape(frm, 40)}\n"
            f"🕒 {esc(when)}"
        )
    else:
        text = (
            f"🔑 <b>Latest OTP</b>\n\n"
            f"📧 <code>{esc(data['email'])}</code>\n\n"
            f"<i>No OTP found yet.</i>\n"
            f"Checked the inbox — no 6-digit verification code was detected."
        )

    kb = InlineKeyboardMarkup([
        [B("Check Again", cb=f"otp:{email_id}", icon="refresh", style=PRIMARY)],
        [B("Open Inbox", cb=f"mail:{email_id}", icon="mail", style=SUCCESS)],
        [B("My Mailboxes", cb="cmd:list", icon="inbox", style=PRIMARY)],
    ])

    if edit_message_id:
        try:
            await bot.edit_message_text(
                chat_id=chat_id, message_id=edit_message_id,
                text=text, parse_mode='HTML', reply_markup=kb,
            )
            return
        except Exception:
            pass
    await bot.send_message(chat_id=chat_id, text=text, parse_mode='HTML', reply_markup=kb)


async def show_message(chat_id, mid, bot):
    row = db_get_message_by_id(mid)
    if not row or not _owns_email(chat_id, row["email_id"]):
        await bot.send_message(chat_id=chat_id, text="❌ Message not found or access denied.", parse_mode='HTML', reply_markup=back_keyboard())
        return

    try:
        links = json.loads(row["links"]) if row["links"] else []
    except Exception:
        links = []

    raw_body = row["body"] or "(No body content)"
    formatted_body = format_body_with_links(raw_body)

    header = (
        f"📩 <b>Message</b>\n\n"
        f"👤 <b>From:</b> {md_escape(row['from_addr'], 60)}\n"
        f"📌 <b>Subject:</b> {md_escape(row['subject'], 80)}\n"
        f"🕒 <b>Time:</b> {esc(to_ist(row['received_at']))}\n"
    )
    if row["otp"]:
        header += f"🔑 <b>OTP:</b> <code>{esc(row['otp'])}</code>\n"
    header += "\n──────────────\n"

    kb = build_message_keyboard(links, mid, row["email_id"], include_nav=True)

    LIMIT = 3900
    full = header + formatted_body
    if len(full) <= LIMIT:
        await bot.send_message(chat_id=chat_id, text=full, parse_mode='HTML', reply_markup=kb)
        return

    await bot.send_message(chat_id=chat_id, text=header.rstrip(), parse_mode='HTML')
    chunks = [raw_body[i:i + 3400] for i in range(0, len(raw_body), 3400)]
    for idx, chunk in enumerate(chunks):
        last = idx == len(chunks) - 1
        prefix = f"<b>Part {idx + 1}/{len(chunks)}</b>\n" if len(chunks) > 1 else ""
        await bot.send_message(
            chat_id=chat_id,
            text=prefix + format_body_with_links(chunk),
            parse_mode='HTML',
            reply_markup=kb if last else None,
        )


# ── Message shim so the same handlers work for buttons ──────
class _MessageShim:
    """Mimics update.message so existing command handlers can be reused."""

    def __init__(self, bot, chat_id: int):
        self.bot = bot
        self.chat_id = chat_id
        self.chat = type("Chat", (), {"id": chat_id})()

    async def reply_text(self, text, **kwargs):
        return await self.bot.send_message(chat_id=self.chat_id, text=text, **kwargs)


class _UpdateShim:
    """Mimics an Update object (with .message and .effective_user)."""

    def __init__(self, real_update: Update, bot, chat_id: int):
        self._real = real_update
        self.effective_user = real_update.effective_user
        self.effective_chat = real_update.effective_chat
        self.callback_query = real_update.callback_query
        self.message = _MessageShim(bot, chat_id)


# ── /start & /menu ──
BANNER_VIDEO = os.getenv("BANNER_VIDEO", "banner.mp4")


def _plain_len(html_text: str) -> int:
    """Approximate rendered length (Telegram counts text, not entity tags)."""
    t = re.sub(r"<[^>]+>", "", html_text or "")
    return len(unescape(t))


def banner_caption(user_id: int) -> str:
    """Clean, refined menu text (<=1024 chars) with clickable commands."""
    return menu_text(user_id)


_BANNER_ICONS = [
    ("6129639980387015660", "\U0001F680"), ("5828049232287767432", "\u2699\ufe0f"),
    ("6269490656779965144", "\U0001F310"), ("5953835475629251780", "\U0001F4E5"),
    ("5251276970301335582", "\U0001F4C4"), ("6239930832128056797", "\U0001F4CA"),
    ("6271611232457855630", "\u274C"), ("6120508597454560415", "\U0001F525"),
    ("5447448489149625830", "\U0001F4E1"), ("6010403703905850569", "\U0001F451"),
    ("6285088169817805553", "\u2728"), ("6104835156978180672", "\u2b50"),
]


BOT_USERNAME = os.getenv("BOT_USERNAME", "qureshi_cloudbot")


def _dl(payload: str) -> str:
    return "https://t.me/" + BOT_USERNAME + "?start=" + payload


def _banner_buttons(user_id: int) -> str:
    """Inline buttons inside the rich message (deep links -> no extra message)."""
    q = _te
    def btn(label, payload, style, icon):
        return ('<tg-button width="50%" type="url" url="' + _dl(payload)
                + '" style="' + style + '">' + q(icon[0], icon[1]) + " "
                + label + "</tg-button>")
    rows = [
        [btn("Create Email", "create", "success", ("6129639980387015660", "\U0001F680")),
         btn("My Emails", "list", "primary", ("5953835475629251780", "\U0001F4E5"))],
        [btn("Domains", "domain", "primary", ("6269490656779965144", "\U0001F310")),
         btn("Stats", "stats", "primary", ("6239930832128056797", "\U0001F4CA"))],
    ]
    if is_admin(user_id):
        rows.append([btn("Admin Panel", "admin", "danger",
                         ("6010403703905850569", "\U0001F451"))])
    return "".join('<tg-button-row align="center">' + "".join(r) + "</tg-button-row>"
                   for r in rows)


def banner_html(user_id: int) -> str:
    """Clean, refined start/menu message with clickable commands."""
    return menu_text(user_id)


def admin_panel_html() -> str:
    """ONE premium admin panel: every admin feature, grouped, with live stats."""
    q = _te
    try:
        n_users = len(db_get_all_users())
    except Exception:
        n_users = 0
    try:
        n_banned = len(db_get_banned())
    except Exception:
        n_banned = 0
    try:
        n_chan = len(db_get_channels(active_only=True))
    except Exception:
        n_chan = 0
    try:
        n_allowed = len(db_get_allowed_users())
    except Exception:
        n_allowed = 0
    n_inbox = len(temp_emails)
    n_admin = len(ADMIN_IDS)

    groups = [
        ("Users & Access", "users", [
            ("Broadcast",    "broadcast",  "success", "\U0001F4E1"),
            ("Ban User",     "ban",        "danger",  "\u274C"),
            ("Unban User",   "unban",      "success", "\u2705"),
            ("Banned List",  "banned",     "danger",  "\U0001F6E1"),
            ("Allow User",   "allow",      "success", "\u2705"),
            ("Revoke User",  "revoke",     "danger",  "\U0001F512"),
            ("Allowed Users", "allowed",   "primary", "\U0001F465"),
            ("All Emails",   "allmail",    "primary", "\U0001F4E5"),
        ]),
        ("Channels & Force-Join", "globe", [
            ("Add Channel",  "addchannel", "success", "\U0001F517"),
            ("Channels",     "channels",   "primary", "\U0001F310"),
        ]),
        ("Database", "doc", [
            ("Backup DB",    "exportdb",   "success", "\U0001F4C4"),
            ("Readable JSON","exportjson", "primary", "\U0001F4CB"),
            ("Import DB",    "importdb",   "danger",  "\U0001F504"),
            ("DB Info",      "dbinfo",     "primary", "\U0001F4CA"),
        ]),
        ("System & Info", "gear", [
            ("Maintenance: ON" if is_maintenance() else "Maintenance: OFF",
                             "maintenance", "danger" if is_maintenance() else "success", "\u2699"),
            ("Stats",        "stats",      "primary", "\U0001F4CA"),
            ("Logs",         "logs",       "primary", "\U0001F4CB"),
            ("Admins",       "admins",     "success", "\U0001F451"),
            ("Domains",      "domain",     "primary", "\U0001F310"),
            ("Help",         "help",       "primary", "\u2139"),
            ("My Info",      "myinfo",     "primary", "\U0001F464"),
        ]),
    ]

    out = [hero("Admin Panel", "Sab control ek hi jagah", "crown")]
    out.append(kv_table([
        ("Total Users", str(n_users)),
        ("Live Inboxes", str(n_inbox)),
        ("Allowed Users", str(n_allowed)),
        ("Banned Users", str(n_banned)),
        ("Force-Join Channels", str(n_chan)),
        ("Admins", str(n_admin)),
        ("Maintenance Mode", "ON" if is_maintenance() else "OFF"),
    ], head=["Metric", "Value"]))

    k = 0
    for title, icon, acts in groups:
        out.append(subsec(title, icon))
        out.append(grid_table(
            ["Command", "Kaam"],
            [("<code>/" + pl + "</code>", lb) for lb, pl, _s, _u in acts]))
        for i in range(0, len(acts), 2):
            pair = acts[i:i + 2]
            cells = []
            for lb, pl, st, _u in pair:
                eid, uni = _BANNER_ICONS[k % len(_BANNER_ICONS)]
                k += 1
                cells.append(
                    '<tg-button width="50%" type="url" url="' + _dl(pl)
                    + '" style="' + st + '">' + q(eid, uni) + " " + lb + "</tg-button>")
            out.append('<tg-button-row align="center">' + "".join(cells) + "</tg-button-row>")

    out.append("<hr/><footer>" + q("6285088169817805553", "\u2728")
               + " <i>Admin only \u2022 neeche ke keyboard se bhi sab chalega</i></footer>")
    return "".join(out)


# ── Database backup / import ────────────────────────────────────────────────

DB_IMPORT_PENDING = set()
DB_BACKUP_DIR = "db_backups"
DB_TABLES = ("users", "allowed_users", "banned_users", "force_join",
             "emails", "received_messages")


def _db_validate(path):
    """True if the uploaded file is a real SQLite DB with our tables."""
    try:
        conn = sqlite3.connect(path)
        names = {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        conn.close()
    except Exception as e:
        return False, "SQLite file nahi hai: " + str(e), set()
    if "users" not in names:
        return False, "Is DB me <code>users</code> table nahi mili.", names
    return True, "", names


def _db_counts():
    out = {}
    for t in DB_TABLES:
        try:
            with get_db() as conn:
                out[t] = conn.execute("SELECT COUNT(*) FROM " + t).fetchone()[0]
        except Exception:
            out[t] = 0
    return out


def db_stats_table():
    c = _db_counts()
    return kv_table([
        ("Users", str(c.get("users", 0))),
        ("Allowed Users", str(c.get("allowed_users", 0))),
        ("Banned Users", str(c.get("banned_users", 0))),
        ("Force-Join Channels", str(c.get("force_join", 0))),
        ("Saved Inboxes", str(c.get("emails", 0))),
        ("Saved Messages", str(c.get("received_messages", 0))),
    ], head=["Table", "Rows"])


async def db_info_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    upsert_user(user.id, user.username, user.full_name)
    if not is_admin(user.id):
        await update.message.reply_text(unauthorized_text(), parse_mode='HTML')
        return
    size = 0
    try:
        size = os.path.getsize(DB_PATH)
    except Exception:
        pass
    html = (hero("Database Info", "Bot DB ki halat", "stats")
            + db_stats_table()
            + kv_table([("DB File", "<code>" + DB_PATH + "</code>"),
                            ("Size", str(round(size / 1024.0, 1)) + " KB"),
                            ("Backups", str(len(os.listdir(DB_BACKUP_DIR)))
                             if os.path.isdir(DB_BACKUP_DIR) else "0"),
                            ("GitHub Backup", esc(hosting.status_text()))],
                           head=["Item", "Value"]))
    await update.message.reply_text(
        html, parse_mode='HTML',
        reply_markup=InlineKeyboardMarkup([
            [B("Backup DB (.db)", cb="cmd:exportdb", icon="doc", style=PRIMARY),
             B("Readable JSON", cb="cmd:exportjson", icon="clipboard", style=SUCCESS)],
            [B("Import DB", cb="cmd:importdb", icon="refresh", style=DANGER)],
        ]))


async def export_db_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Admin: bot current DB file bhej deta hai (backup)."""
    user = update.effective_user
    upsert_user(user.id, user.username, user.full_name)
    if not is_admin(user.id):
        await update.message.reply_text(unauthorized_text(), parse_mode='HTML')
        return

    ts = datetime.now(IST).strftime("%Y%m%d_%H%M%S")
    fname = "tempmail_bot_" + ts + ".db"
    cap = (hero("Database Backup", "Poora DB file ke roop me", "doc")
           + db_stats_table()
           + note("Is file ko sambhal ke rakho \u2014 Import DB se sab wapas aa jayega."))

    # 1) plain HTTP Bot API multipart (most reliable from this host)
    try:
        with open(DB_PATH, "rb") as fh:
            r = requests.post(
                f"{API}/sendDocument",
                data={"chat_id": str(user.id),
                      "caption": to_plain(cap)[:1000],
                      "parse_mode": "HTML"},
                files={"document": (fname, fh,
                                    "application/x-sqlite3")},
                timeout=120)
        if r.ok:
            return
        print("http sendDocument failed: " + r.text[:200])
    except Exception as e:
        print(f"http sendDocument error: {e}")

    # 2) fallback: bot layer (Telethon)
    try:
        await context.bot.send_document(
            chat_id=user.id, document=DB_PATH, filename=fname,
            caption=cap, parse_mode='HTML')
    except Exception as e:
        await update.message.reply_text(
            hero("Backup Failed", "File bhej nahi paya", "warning")
            + note(esc(e)), parse_mode='HTML')



async def maintenance_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Admin-only: toggle maintenance mode, backup DB to GitHub when ON, and notify all users."""
    user = update.effective_user
    upsert_user(user.id, user.username, user.full_name)
    if not is_admin(user.id):
        await update.message.reply_text(unauthorized_text(), parse_mode='HTML')
        return

    new_state = not is_maintenance()
    set_maintenance(new_state)

    if new_state:
        status_msg = await update.message.reply_text(
            "⏳ <b>Enabling Maintenance Mode...</b>\n"
            "Backing up latest dataset to GitHub and notifying users...",
            parse_mode='HTML',
        )
        gh_note = "GitHub backup disabled"
        if hosting.ENABLED:
            ok, info = await asyncio.to_thread(hosting.backup_now, "maintenance")
            gh_note = f"{'✅' if ok else '⚠️'} {esc(info)}"

        broadcast_msg = (
            "<b>Bot is under maintenance</b>\n"
            "You'll be notified as soon as bot gets back on."
        )
        users = db_get_all_users()
        sent = failed = 0
        for u in users:
            uid = u["user_id"]
            if is_banned(uid):
                continue
            try:
                await context.bot.send_message(
                    chat_id=uid, text=broadcast_msg, parse_mode='HTML'
                )
                sent += 1
            except Exception:
                failed += 1
            await asyncio.sleep(0.05)

        summary = (
            f"🔧 <b>Maintenance Mode: ON</b>\n\n"
            f"• <b>GitHub Backup:</b> {gh_note}\n"
            f"• <b>Users Notified:</b> {sent} (Failed: {failed})\n"
            f"• <b>Time (IST):</b> {now_ist()}"
        )
        try:
            await status_msg.edit_text(summary, parse_mode='HTML')
        except Exception:
            await update.message.reply_text(summary, parse_mode='HTML')
    else:
        status_msg = await update.message.reply_text(
            "⏳ <b>Disabling Maintenance Mode...</b>\n"
            "Notifying all users that the bot is back online...",
            parse_mode='HTML',
        )
        broadcast_msg = "<b>BOT IS ONLINE</b>"
        users = db_get_all_users()
        sent = failed = 0
        for u in users:
            uid = u["user_id"]
            if is_banned(uid):
                continue
            try:
                await context.bot.send_message(
                    chat_id=uid, text=broadcast_msg, parse_mode='HTML'
                )
                sent += 1
            except Exception:
                failed += 1
            await asyncio.sleep(0.05)

        summary = (
            f"✅ <b>Maintenance Mode: OFF</b>\n\n"
            f"• <b>Broadcast Sent:</b> <b>BOT IS ONLINE</b>\n"
            f"• <b>Users Notified:</b> {sent} (Failed: {failed})\n"
            f"• <b>Time (IST):</b> {now_ist()}"
        )
        try:
            await status_msg.edit_text(summary, parse_mode='HTML')
        except Exception:
            await update.message.reply_text(summary, parse_mode='HTML')


async def export_json_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Admin-only: export a clean, human-readable JSON snapshot of the entire database."""
    user = update.effective_user
    upsert_user(user.id, user.username, user.full_name)
    if not is_admin(user.id):
        await update.message.reply_text(unauthorized_text(), parse_mode='HTML')
        return

    with get_db(track=False) as conn:
        users = [dict(r) for r in conn.execute("SELECT * FROM users ORDER BY first_seen DESC").fetchall()]
        allowed = [dict(r) for r in conn.execute("SELECT * FROM allowed_users ORDER BY allowed_at DESC").fetchall()]
        banned = [dict(r) for r in conn.execute("SELECT * FROM banned_users ORDER BY banned_at DESC").fetchall()]
        channels = [dict(r) for r in conn.execute("SELECT * FROM force_join ORDER BY id").fetchall()]
        emails = []
        for r in conn.execute("SELECT * FROM emails ORDER BY created DESC").fetchall():
            d = dict(r)
            try:
                d["meta"] = json.loads(d["meta"]) if d.get("meta") else {}
            except Exception:
                pass
            emails.append(d)
        messages = []
        for r in conn.execute(
            "SELECT id, email_id, msg_id, from_addr, subject, body, otp, links, received_at "
            "FROM received_messages ORDER BY id DESC"
        ).fetchall():
            d = dict(r)
            d["received_at"] = to_ist(d.get("received_at"))
            try:
                d["links"] = json.loads(d["links"]) if d.get("links") else []
            except Exception:
                pass
            messages.append(d)

    snapshot = {
        "exported_at_ist": now_ist(),
        "maintenance_mode": is_maintenance(),
        "summary": {
            "users": len(users),
            "allowed_users": len(allowed),
            "banned_users": len(banned),
            "force_join_channels": len(channels),
            "mailboxes": len(emails),
            "received_messages": len(messages),
        },
        "users": users,
        "allowed_users": allowed,
        "banned_users": banned,
        "force_join_channels": channels,
        "mailboxes": emails,
        "received_messages": messages,
    }

    payload_bytes = json.dumps(snapshot, indent=2, ensure_ascii=False).encode("utf-8")
    ts = datetime.now(IST).strftime("%Y%m%d_%H%M%S")
    fname = f"tempmail_readable_{ts}.json"
    cap = (
        f"📋 <b>Human-Readable Database Snapshot</b>\n"
        f"🕒 <b>Exported (IST):</b> {now_ist()}\n"
        f"👥 <b>Users:</b> {len(users)} • 📧 <b>Mailboxes:</b> {len(emails)} • 📨 <b>Messages:</b> {len(messages)}"
    )
    await context.bot.send_document(
        chat_id=user.id,
        document=payload_bytes,
        filename=fname,
        caption=cap,
        parse_mode='HTML',
    )


async def import_db_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Admin: import mode on — agla .db document accept hoga."""
    user = update.effective_user
    upsert_user(user.id, user.username, user.full_name)
    if not is_admin(user.id):
        await update.message.reply_text(unauthorized_text(), parse_mode='HTML')
        return
    DB_IMPORT_PENDING.add(user.id)
    html = (hero("Import Database", "Purana DB wapas laao", "refresh")
            + kv_table([
                ("Step 1", "Neeche <b>Backup DB</b> se current DB save karo"),
                ("Step 2", "Purani <code>.db</code> file yahan bhejo (document)"),
                ("Step 3", "Bot validate karke replace karega + users wapas"),
            ], head=["Step", "Kaam"])
            + note("Import ke baad sab users, allowed list, banned list, "
                       "channels aur inboxes wapas aa jayenge \u2014 broadcast bhi chalega.")
            + "<hr/><footer>" + _te("6285088169817805553", "\u2728")
            + " <i>Ab .db file bhejo \u2014 main wait kar raha hoon</i></footer>")
    await update.message.reply_text(
        html, parse_mode='HTML',
        reply_markup=InlineKeyboardMarkup([[
            B("Backup DB", cb="cmd:exportdb", icon="doc", style=PRIMARY),
            B("Admin Panel", cb="cmd:adminpanel", icon="shield", style=SUCCESS),
        ]]))


async def db_restore(path, bot, chat_id):
    """Validate + replace DB, reload memory, restart monitors, report."""
    ok, err, _names = _db_validate(path)
    if not ok:
        await bot.send_message(
            chat_id,
            hero("Import Failed", "File valid nahi hai", "cross")
            + note(err), parse_mode='HTML')
        return False

    os.makedirs(DB_BACKUP_DIR, exist_ok=True)
    ts = datetime.now(IST).strftime("%Y%m%d_%H%M%S")
    bak = os.path.join(DB_BACKUP_DIR, "backup_" + ts + ".db")
    try:
        if os.path.exists(DB_PATH):
            shutil.copy2(DB_PATH, bak)
    except Exception as e:
        print(f"db backup error: {e}")

    try:
        shutil.copy2(path, DB_PATH)
    except Exception as e:
        await bot.send_message(
            chat_id,
            hero("Import Failed", "File replace nahi hui", "cross")
            + note(esc(e)), parse_mode='HTML')
        return False

    init_db()
    temp_emails.clear()
    temp_emails.update(db_load_active_emails())
    DB_IMPORT_PENDING.discard(chat_id)
    hosting.mark_dirty()

    started = 0
    if bot is not None:
        for eid, d in list(temp_emails.items()):
            try:
                asyncio.create_task(monitor_email(
                    d["email"], d["token"], bot, d.get("created_by"),
                    d.get("provider", "mailtm"), d.get("meta", {})))
                started += 1
            except Exception as e:
                print(f"monitor resume error: {e}")

    html = (hero("Database Imported", "Sab kuch wapas aa gaya", "check")
            + db_stats_table()
            + note("Monitors resumed: <b>" + str(started) + "</b> \u2022 "
                       "Backup: <code>" + bak + "</code>")
            + "<hr/><footer>" + _te("6285088169817805553", "\u2728")
            + " <i>Ab /broadcast chalao \u2014 users sab wapas hain</i></footer>")
    await bot.send_message(chat_id, html, parse_mode='HTML')
    return True


async def send_banner(bot, chat_id, caption=None, reply_markup=None,
                      reply_keyboard=None):
    """ONE single message: video + rich body + inline buttons + bottom keyboard.

    The persistent reply keyboard is attached to this very message, so no
    separate "Keyboard ready" notice is ever sent.
    """
    cap = caption or banner_html(chat_id)
    kb = reply_keyboard if reply_keyboard is not None else reply_markup

    path = BANNER_VIDEO
    sent = False
    if path and os.path.exists(path):
        try:
            await bot.send_video(chat_id=chat_id, video=path, caption=cap,
                                 parse_mode='HTML', reply_markup=kb)
            sent = True
        except Exception as e:
            print(f"banner send failed: {e}")

    if not sent:
        await bot.send_message(chat_id=chat_id, text=cap,
                               parse_mode='HTML', reply_markup=kb)


# ──────────────────── /start & /menu ────────────────────
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    upsert_user(user.id, user.username, user.full_name)

    if not is_admin(user.id) and is_maintenance():
        await update.message.reply_text(maintenance_notice_text(), parse_mode='HTML')
        return

    if not is_allowed(user.id):
        await update.message.reply_text(unauthorized_text(), parse_mode='HTML')
        return

    # 1) force-join gate
    missing = await check_force_join(context.bot, user.id)
    if missing:
        await update.message.reply_text(
            force_join_text(missing), parse_mode='HTML',
            reply_markup=force_join_keyboard(missing),
        )
        return

    # 2) deep-link payload -> run that action
    payload = " ".join(context.args).strip().lower() if context.args else ""
    if payload:
        if payload == "admin":
            if not is_admin(user.id):
                await update.message.reply_text(unauthorized_text(), parse_mode='HTML')
                return
            await context.bot.send_message(
                chat_id=user.id, text=admin_panel_html(), parse_mode='HTML',
                reply_markup=build_reply_keyboard(user.id))
            return
        fn = COMMAND_MAP.get(payload)
        func = globals().get(fn) if fn else None
        if func:
            context.args = []
            try:
                await func(update, context)
                return
            except Exception as e:
                print(f"payload {payload} error: {e}")

    # 3) clean start card with focused inline buttons + bottom keyboard
    await context.bot.send_message(
        chat_id=user.id,
        text=menu_text(user.id),
        parse_mode='HTML',
        reply_markup=build_main_keyboard(user.id),
    )
    await context.bot.send_message(
        chat_id=user.id,
        text="⌨️ <i>Quick action keyboard enabled below.</i>",
        parse_mode='HTML',
        reply_markup=build_reply_keyboard(user.id),
    )


async def menu_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Same as /start but always available."""
    await start(update, context)


# ── Button press dispatcher ─────────────────────────────────
COMMAND_MAP = {
    "create":  "create_email",
    "list":    "list_emails",
    "delall":  "delete_all",
    "stats":   "stats_cmd",
    "allowed": "allowed_cmd",
    "logs":    "logs_cmd",
    "admins":  "admins_cmd",
    "domain":  "domain_cmd",
    "broadcast": "broadcast_cmd",
    "ban":       "ban_cmd",
    "unban":     "unban_cmd",
    "banned":    "banned_cmd",
    "addchannel": "addchannel_cmd",
    "channels":  "channels_cmd",
    "adminpanel": "admin_panel_cmd",
    "allow":      "allow_user_cmd",
    "revoke":     "revoke_user_cmd",
    "allmail":    "all_emails_cmd",
    "exportdb":   "export_db_cmd",
    "importdb":   "import_db_cmd",
    "dbinfo":     "db_info_cmd",
    "exportjson": "export_json_cmd",
    "providercheck": "providercheck_cmd",
    "maintenance":"maintenance_cmd",
    "inboxcheck": "inbox_check_cmd",
    "copyid":     "copy_id_cmd",
    "help":       "help_cmd",
    "ping":       "ping_cmd",
    "myinfo":     "myinfo_cmd",
    "about":      "about_cmd",
}


async def button_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    user = update.effective_user
    upsert_user(user.id, user.username, user.full_name)
    await query.answer()

    data = query.data or ""

    # ── Home / refresh ──
    if data == "home":
        PENDING.pop(user.id, None)
        try:
            await query.edit_message_text(
                menu_text(user.id),
                parse_mode='HTML',
                reply_markup=build_main_keyboard(user.id),
            )
        except Exception:
            await context.bot.send_message(
                chat_id=user.id, text=menu_text(user.id),
                parse_mode='HTML', reply_markup=build_main_keyboard(user.id),
            )
        return

    if not is_admin(user.id) and is_maintenance():
        await context.bot.send_message(
            chat_id=user.id, text=maintenance_notice_text(), parse_mode='HTML'
        )
        return

    if not is_allowed(user.id):
        await context.bot.send_message(
            chat_id=user.id, text=unauthorized_text(), parse_mode='HTML'
        )
        return

    # ── Domain picker pagination ──
    if data.startswith("domp:"):
        try:
            page = int(data.split(":", 1)[1])
        except ValueError:
            page = 0
        await show_domain_picker(update, context, edit=True, page=page)
        return

    # ── Provider check marking actions (admin only) ──
    if data.startswith("pchk:"):
        if not is_admin(user.id):
            await context.bot.send_message(
                chat_id=user.id, text=unauthorized_text(), parse_mode='HTML'
            )
            return
        action = data.split(":", 1)[1]
        rec = LAST_PROVIDER_CHECK.get(user.id) or {}
        items = rec.get("results") or []

        if action == "apply_all":
            if not items:
                await context.bot.send_message(
                    chat_id=user.id,
                    text="ℹ️ Run /providercheck first to get live domain results.",
                    parse_mode='HTML',
                )
                return
            db_set_many_domain_statuses(
                [(it["domain"], it["provider"], it["ok"]) for it in items]
            )
        elif action == "all_on":
            targets = items if items else [{"domain": r["domain"], "provider": r["provider"]} for r in _get_domains()]
            db_set_many_domain_statuses([(it["domain"], it["provider"], True) for it in targets])
        elif action == "all_off":
            targets = items if items else [{"domain": r["domain"], "provider": r["provider"]} for r in _get_domains()]
            db_set_many_domain_statuses([(it["domain"], it["provider"], False) for it in targets])
        elif action.startswith("toggle:"):
            try:
                t_idx = int(action.split(":", 1)[1])
            except ValueError:
                return
            if 0 <= t_idx < len(items):
                it = items[t_idx]
                cur = is_domain_working(it["domain"])
                db_set_domain_status(it["domain"], it["provider"], not cur)
        elif action == "custom_text":
            PENDING_DOMAIN_MARK[user.id] = {
                "mode": "text_input",
                "msg_id": getattr(query.message, "message_id", None),
            }
            await context.bot.send_message(
                chat_id=user.id,
                text=(
                    "✏️ <b>Mark Domains for Users</b>\n\n"
                    "Send domain names with <code>+</code> (active ✅) or <code>-</code> (inactive ❌), separated by spaces or commas.\n"
                    "Example: <code>-chd.com, +ueu7rifj.com</code>"
                ),
                parse_mode='HTML',
            )
            return

        updated_text = _format_providercheck_report(items) if items else (
            "✅ <b>Domain statuses updated for users!</b>\nUse /domain to view ✅ / ❌ buttons."
        )
        updated_kb = _build_providercheck_mark_keyboard(user.id)
        if len(updated_text) > 3950:
            updated_text = updated_text[:3930] + "\n<i>…truncated</i>"
        try:
            await query.edit_message_text(updated_text, parse_mode='HTML', reply_markup=updated_kb)
        except Exception:
            await context.bot.send_message(chat_id=user.id, text=updated_text, parse_mode='HTML', reply_markup=updated_kb)
        return

    # ── Domain chosen -> random or custom ──
    if data.startswith("dom:"):
        domain = data.split(":", 1)[1]
        if not is_admin(user.id) and not is_domain_working(domain):
            await context.bot.send_message(
                chat_id=user.id,
                text=f"❌ <b>Domain Inactive</b>\n\n<code>@{esc(domain)}</code> is currently marked as not working.",
                parse_mode='HTML',
            )
            return
        PENDING.pop(user.id, None)
        PENDING_DOMAIN.pop(user.id, None)
        try:
            await query.edit_message_text(
                name_picker_text(domain), parse_mode='HTML',
                reply_markup=build_name_keyboard(domain),
            )
        except Exception:
            await context.bot.send_message(
                chat_id=user.id, text=name_picker_text(domain),
                parse_mode='HTML', reply_markup=build_name_keyboard(domain),
            )
        return

    # ── Random name on the chosen domain ──
    if data.startswith("newrand:"):
        domain = data.split(":", 1)[1]
        PENDING.pop(user.id, None)
        PENDING_DOMAIN.pop(user.id, None)
        shim = _UpdateShim(update, context.bot, user.id)
        context.args = []
        try:
            await create_email(shim, context, domain=domain)
        except Exception as e:
            await context.bot.send_message(
                chat_id=user.id, text=f"❌ Error: {esc(e)}", parse_mode='HTML')
        return

    # ── Custom name on the chosen domain ──
    if data.startswith("newcustom:"):
        domain = data.split(":", 1)[1]
        PENDING[user.id] = "custom"
        PENDING_DOMAIN[user.id] = domain
        try:
            await query.edit_message_text(
                f"⚙️ <b>Custom Name</b>\n\n"
                f"🌐 Domain: <code>@{esc(domain)}</code>\n\n"
                f"Ab sirf naam likhein (bina @domain ke).\n"
                f"<i>Example:</i> <code>ubaid4344</code>",
                parse_mode='HTML',
            )
        except Exception:
            await context.bot.send_message(
                chat_id=user.id,
                text=f"⚙️ Naam likhein — domain <code>@{esc(domain)}</code>",
                parse_mode='HTML',
            )
        return

    # ── Retry a failed create with the same name ──
    if data.startswith("retry:"):
        name = data.split(":", 1)[1]
        shim = _UpdateShim(update, context.bot, user.id)
        context.args = [name]
        try:
            await create_email(shim, context)
        except Exception as e:
            await context.bot.send_message(chat_id=user.id, text=f"❌ Error: {esc(e)}", parse_mode='HTML')
        return

    # ── Per-email inbox views ──
    if data == "allmail":
        shim = _UpdateShim(update, context.bot, user.id)
        await all_emails_cmd(shim, context)
        return

    if data.startswith("mail:"):
        eid = data.split(":", 1)[1]
        await show_email_card(user.id, eid, context.bot, edit_message_id=query.message.message_id)
        return

    if data.startswith("otp:"):
        eid = data.split(":", 1)[1]
        await show_live_otp(user.id, eid, context.bot, edit_message_id=query.message.message_id)
        return

    if data.startswith("msg:"):
        try:
            mid = int(data.split(":", 1)[1])
        except ValueError:
            return
        await show_message(user.id, mid, context.bot)
        return

    if data.startswith("txt:") or data.startswith("html:"):
        kind, raw_mid = data.split(":", 1)
        try:
            mid = int(raw_mid)
        except ValueError:
            return
        row = db_get_message_by_id(mid)
        if not row or not _owns_email(user.id, row["email_id"]):
            await context.bot.send_message(chat_id=user.id, text="❌ Message not found or access denied.", parse_mode='HTML')
            return
        try:
            links = json.loads(row["links"]) if row["links"] else []
        except Exception:
            links = []
        subject = row["subject"] or "No Subject"
        from_addr = row["from_addr"] or "Unknown"
        received_at = row["received_at"] or ""
        safe_subject = re.sub(r'[^\w\-]', '_', subject)[:40] or "email"

        if kind == "txt":
            content_bytes = build_email_txt(
                from_addr, subject, received_at, row["body"] or "", links
            ).encode("utf-8")
            filename = f"{safe_subject}_{mid}.txt"
            cap = f"📄 <b>Text Export</b> — {md_escape(subject, 80)}"
        else:
            raw_html = ""
            try:
                raw_html = row["raw_html"] or ""
            except Exception:
                raw_html = ""
            if not raw_html.strip():
                escaped_body = esc(row["body"] or "(No body content)").replace("\n", "<br>\n")
                raw_html = (
                    f"<!doctype html><html><head><meta charset='utf-8'><title>{esc(subject)}</title></head>"
                    f"<body style='font-family:sans-serif;max-width:720px;margin:24px auto;line-height:1.5'>"
                    f"<h3>{esc(subject)}</h3><p><b>From:</b> {esc(from_addr)}<br><b>Date:</b> {esc(received_at)}</p><hr>"
                    f"<div>{escaped_body}</div></body></html>"
                )
            content_bytes = raw_html.encode("utf-8")
            filename = f"{safe_subject}_{mid}.html"
            cap = f"🌐 <b>HTML Export</b> — {md_escape(subject, 80)}"

        await context.bot.send_document(
            chat_id=user.id,
            document=content_bytes,
            filename=filename,
            caption=cap,
            parse_mode='HTML',
        )
        return

    if data.startswith("del:"):
        eid = data.split(":", 1)[1]
        data_row = temp_emails.get(eid)
        if not data_row or not _owns_email(user.id, eid):
            await context.bot.send_message(chat_id=user.id, text="❌ Mailbox not found or access denied.", parse_mode='HTML')
            return
        await context.bot.send_message(
            chat_id=user.id,
            text=f"🗑 <b>Delete this mailbox?</b>\n\n📧 <code>{esc(data_row['email'])}</code>\n🆔 <code>{esc(eid)}</code>",
            parse_mode='HTML',
            reply_markup=InlineKeyboardMarkup([
                [B("Yes, Delete", cb=f"delyes:{eid}", icon="cross", style=DANGER),
                 B("Cancel", cb=f"mail:{eid}", icon="wave", style=PRIMARY)],
            ]),
        )
        return

    if data.startswith("delyes:"):
        eid = data.split(":", 1)[1]
        if not _owns_email(user.id, eid):
            await context.bot.send_message(chat_id=user.id, text="❌ Access denied.", parse_mode='HTML')
            return
        if eid in temp_emails:
            del temp_emails[eid]
            db_delete_email(eid)
        try:
            await query.edit_message_text(
                f"✅ Deleted mailbox <code>{esc(eid)}</code>", parse_mode='HTML',
                reply_markup=InlineKeyboardMarkup(
                    [[B("My Mailboxes", cb="cmd:list", icon="inbox", style=PRIMARY)]]
                ),
            )
        except Exception:
            await context.bot.send_message(chat_id=user.id, text=f"✅ Deleted mailbox <code>{esc(eid)}</code>", parse_mode='HTML')
        return

    # ── Commands that need an argument ──
    if data.startswith("ask:"):
        action = data.split(":", 1)[1]
        if action in ("allow", "revoke", "broadcast", "ban", "unban",
                      "addchannel") and not is_admin(user.id):
            await context.bot.send_message(
                chat_id=user.id, text=unauthorized_text(), parse_mode='HTML'
            )
            return
        PENDING[user.id] = action
        sent = await context.bot.send_message(
            chat_id=user.id, text=ASK_TEXT[action],
            parse_mode='HTML', reply_markup=back_keyboard(),
        )
        PENDING_PROMPT[user.id] = sent.message_id
        if action == "broadcast":
            PENDING_BROADCAST[user.id] = sent.message_id
        return

    # ── Verify force-join ──
    if data == "verifyjoin":
        missing = await check_force_join(context.bot, user.id)
        if missing:
            try:
                await query.edit_message_text(
                    force_join_text(missing), parse_mode='HTML',
                    reply_markup=force_join_keyboard(missing))
            except Exception:
                pass
            return
        await send_banner(context.bot, user.id,
                          caption=banner_html(user.id),
                          reply_markup=build_main_keyboard(user.id),
                          reply_keyboard=build_reply_keyboard(user.id))
        return

    # ── Remove force-join channel ──
    if data.startswith("rmchan:"):
        if not is_admin(user.id):
            await context.bot.send_message(
                chat_id=user.id, text=unauthorized_text(), parse_mode='HTML')
            return
        cid = data.split(":", 1)[1]
        ok = db_remove_channel(cid)
        await context.bot.send_message(
            chat_id=user.id,
            text=f"{'✅ Channel removed' if ok else 'ℹ️ Channel nahi mila'} "
                 f"<code>{esc(cid)}</code>", parse_mode='HTML')
        return

    # ── Direct commands ──
    if data.startswith("cmd:"):
        name = data.split(":", 1)[1]
        func_name = COMMAND_MAP.get(name)
        if not func_name:
            return
        func = globals().get(func_name)
        shim = _UpdateShim(update, context.bot, user.id)
        context.args = []
        try:
            await func(shim, context)
        except Exception as e:
            await context.bot.send_message(
                chat_id=user.id, text=f"❌ Error: <code>{esc(e)}</code>", parse_mode='HTML'
            )


async def text_input_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handles text sent after pressing a button that needs an argument."""
    user = update.effective_user
    upsert_user(user.id, user.username, user.full_name)

    if not is_admin(user.id) and is_maintenance():
        await update.message.reply_text(maintenance_notice_text(), parse_mode='HTML')
        return

    dom_mark_state = PENDING_DOMAIN_MARK.pop(user.id, None)
    if dom_mark_state and is_admin(user.id):
        raw_txt = (update.message.text or "").strip()
        tokens = re.split(r"[,\s]+", raw_txt)
        applied = []
        for tok in tokens:
            t = tok.strip().lstrip("@").lower()
            if not t:
                continue
            if t.startswith("-"):
                d_clean = t[1:].lstrip("@")
                if d_clean:
                    db_set_domain_status(d_clean, provider_for_domain(d_clean) or "custom", False)
                    applied.append(f"❌ <code>{esc(d_clean)}</code>")
            elif t.startswith("+"):
                d_clean = t[1:].lstrip("@")
                if d_clean:
                    db_set_domain_status(d_clean, provider_for_domain(d_clean) or "custom", True)
                    applied.append(f"✅ <code>{esc(d_clean)}</code>")
            else:
                db_set_domain_status(t, provider_for_domain(t) or "custom", True)
                applied.append(f"✅ <code>{esc(t)}</code>")

        if applied:
            rec = LAST_PROVIDER_CHECK.get(user.id) or {}
            items = rec.get("results") or []
            reply_txt = (
                "✅ <b>Updated Domain Statuses:</b>\n"
                + "\n".join(applied)
                + "\n\n"
                + (_format_providercheck_report(items) if items else "")
            )
            kb = _build_providercheck_mark_keyboard(user.id) if items else None
            await update.message.reply_text(reply_txt[:3950], parse_mode='HTML', reply_markup=kb)
        else:
            await update.message.reply_text("ℹ️ No valid domains found in input.", parse_mode='HTML')
        return

    action = PENDING.get(user.id)
    if not action:
        # maybe a bottom-keyboard button was pressed
        if await handle_keyboard_text(update, context):
            return
        return  # nothing pending -> ignore

    PENDING.pop(user.id, None)
    value = (update.message.text or "").strip()

    # ── admin text-input actions ──
    if action == "broadcast":
        PENDING_PROMPT.pop(user.id, None)
        PENDING_BROADCAST.pop(user.id, None)
        await _do_broadcast(context.bot, user.id, value,
                            src_chat=getattr(update.effective_chat, "id", user.id),
                            src_mid=getattr(update.message, "message_id", None))
        return
    if action == "ban":
        PENDING_PROMPT.pop(user.id, None)
        await _do_ban(update, context, value)
        return
    if action == "unban":
        PENDING_PROMPT.pop(user.id, None)
        try:
            target = int(value.strip())
        except ValueError:
            await update.message.reply_text("❌ Valid user ID bhejein.", parse_mode='HTML')
            return
        ok = db_unban_user(target)
        await update.message.reply_text(
            f"{'✅' if ok else 'ℹ️'} User <code>{target}</code> "
            f"{'unbanned' if ok else 'ban list me nahi tha'}.", parse_mode='HTML')
        return
    if action == "addchannel":
        PENDING_PROMPT.pop(user.id, None)
        await _do_addchannel(update, context, value)
        return

    prompt_id = PENDING_PROMPT.pop(user.id, None)
    if prompt_id:
        try:
            await context.bot.delete_message(chat_id=user.id, message_id=prompt_id)
        except Exception:
            pass

    func_name = {
        "delete":  "delete_email",
        "history": "history_cmd",
        "allow":   "allow_user_cmd",
        "revoke":  "revoke_user_cmd",
        "custom":  "create_email",
    }.get(action)
    if not func_name:
        return

    func = globals().get(func_name)

    # custom name + chosen domain -> "name@domain"
    if action == "custom":
        dom = PENDING_DOMAIN.pop(user.id, None)
        if dom:
            value = f"{value.split('@')[0]}@{dom}"

    context.args = value.split() if value else []
    try:
        await func(update, context)
    except Exception as e:
        await update.message.reply_text(f"❌ Error: {esc(e)}", parse_mode='HTML')

# ── /allow ────────────────────────────────────────────────────
async def allow_user_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    upsert_user(user.id, user.username, user.full_name)

    if not is_admin(user.id):
        await update.message.reply_text(unauthorized_text(), parse_mode='HTML')
        return

    if not context.args:
        await update.message.reply_text("ℹ️ <b>Usage:</b> <code>/allow &lt;user_id&gt;</code>", parse_mode='HTML')
        return

    try:
        target_id = int(context.args[0])
    except ValueError:
        await update.message.reply_text("❌ <b>Invalid user ID</b> — number hona chahiye.", parse_mode='HTML')
        return

    if is_admin(target_id):
        await update.message.reply_text("👑 Ye user pehle se hi hardcoded admin hai.", parse_mode="HTML")
        return

    db_allow_user(target_id, user.id)
    await update.message.reply_text(
        f"✅ User <code>{target_id}</code> has been <b>allowed</b> to use the bot.", parse_mode='HTML'
    )


# ── /revoke ───────────────────────────────────────────────────
async def revoke_user_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    upsert_user(user.id, user.username, user.full_name)

    if not is_admin(user.id):
        await update.message.reply_text(unauthorized_text(), parse_mode='HTML')
        return

    if not context.args:
        await update.message.reply_text("ℹ️ <b>Usage:</b> <code>/revoke &lt;user_id&gt;</code>", parse_mode='HTML')
        return

    try:
        target_id = int(context.args[0])
    except ValueError:
        await update.message.reply_text("❌ <b>Invalid user ID</b> — number hona chahiye.", parse_mode='HTML')
        return

    if is_admin(target_id):
        await update.message.reply_text("🛡️ Hardcoded admin ko revoke nahi kar sakte.", parse_mode='HTML')
        return

    db_revoke_user(target_id)
    await update.message.reply_text(
        f"🚫 User <code>{target_id}</code> access has been <b>revoked</b>.", parse_mode='HTML'
    )


# ── /allowed ──────────────────────────────────────────────────
async def allowed_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    upsert_user(user.id, user.username, user.full_name)

    if not is_admin(user.id):
        await update.message.reply_text(unauthorized_text(), parse_mode='HTML')
        return

    rows = db_get_allowed_users()
    if not rows:
        await update.message.reply_text("📭 No allowed users yet. Use /allow &lt;user_id&gt;", parse_mode='HTML')
        return

    _rows = []
    for row in rows[:60]:
        name  = esc(row["full_name"] or "\u2014")
        uname = esc("@" + row["username"] if row["username"] else "\u2014")
        _rows.append(("<code>" + str(row["user_id"]) + "</code>", name, uname,
                      esc(str(row["allowed_at"])[:10])))
    _html = (hero("Allowed Users", "Total <b>" + str(len(rows)) + "</b> users",
                      "users")
             + grid_table(["User ID", "Name", "Username", "Since"], _rows))
    await update.message.reply_text(_html, parse_mode='HTML')


# ── /logs ─────────────────────────────────────────────────────
async def logs_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    upsert_user(user.id, user.username, user.full_name)

    if not is_admin(user.id):
        await update.message.reply_text(unauthorized_text(), parse_mode='HTML')
        return

    users = db_get_all_users()
    if not users:
        await update.message.reply_text("📭 Abhi tak koi user record nahi hua.", parse_mode='HTML')
        return

    rows = []
    for u in users:
        role = "\U0001F451 Admin" if u["user_id"] in ADMIN_IDS else (
            "\u2705 Allowed" if is_allowed(u["user_id"]) else "\U0001F6AB Blocked")
        rows.append([str(u["user_id"]), esc(u["full_name"] or "\u2014"),
                     esc(f"@{u['username']}" if u["username"] else "\u2014"),
                     role, esc(str(u["last_active"])[:16])])

    CHUNK = 25
    for i in range(0, len(rows), CHUNK):
        part = rows[i:i + CHUNK]
        head = ""
        if i == 0:
            head = hero("User Logs", "Total <b>" + str(len(users)) + "</b> users",
                            "clipboard")
        head += grid_table(["ID", "Name", "Username", "Role", "Last Active"], part)
        if i + CHUNK >= len(rows):
            head += footer("Page " + str(i // CHUNK + 1) + " / " +
                               str((len(rows) + CHUNK - 1) // CHUNK))
        await update.message.reply_text(head, parse_mode='HTML')


# ─────────────────────────────────────────────────────────────
#  DOMAIN PICKER  (create flow: domain -> random/custom)
# ─────────────────────────────────────────────────────────────
DOMAINS_CACHE = {"rows": [], "ts": 0.0}
DOMAIN_PER_PAGE = 8

_DOM_ICONS = ["globe", "diamond", "rocket", "fire", "star", "bolt",
              "crown", "gift", "party", "sparkles", "heart", "bird",
              "slot", "cool", "robot", "eyes", "hundred", "money",
              "card", "bag", "satellite", "phone", "computer", "link"]
_DOM_STYLES = [SUCCESS, PRIMARY, DANGER]


# ── small utility commands ─────────────────────────────────────
async def help_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    upsert_user(user.id, user.username, user.full_name)
    lines = [
        "ℹ️ <b>Help &amp; Command Guide</b>",
        "──────────────────",
        "• /create — Generate a random disposable email",
        "• /create &lt;name&gt; — Create a custom email address",
        "• /inbox — Check your latest inbox",
        "• /list — View all your active mailboxes",
        "• /domain — Browse available email domains",
        "• /history &lt;id&gt; — View saved messages for a mailbox",
        "• /delete &lt;id&gt; — Delete a specific mailbox",
        "• /delall — Delete all your mailboxes",
        "• /stats — View usage statistics",
        "• /myinfo — View your profile and mailbox count",
        "• /ping — Check bot response latency",
        "",
        "💡 <i>Use the left-side Menu button or the bottom keyboard for one-tap access.</i>",
    ]
    await update.message.reply_text("\n".join(lines), parse_mode='HTML')


async def ping_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    t0 = time.time()
    msg = await update.message.reply_text("⚡ Pinging...", parse_mode='HTML')
    ms = int((time.time() - t0) * 1000)
    visible_count = (
        len(temp_emails)
        if is_admin(user.id)
        else sum(1 for d in temp_emails.values() if d.get("created_by") == user.id)
    )
    text = (
        f"⚡ <b>Pong!</b>\n\n"
        f"• <b>Latency:</b> {ms} ms\n"
        f"• <b>Status:</b> Online\n"
        f"• <b>Active Mailboxes:</b> {visible_count}"
    )
    try:
        await msg.edit_text(text, parse_mode='HTML')
    except Exception:
        await update.message.reply_text(text, parse_mode='HTML')


async def myinfo_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    upsert_user(user.id, user.username, user.full_name)
    role = "Admin" if is_admin(user.id) else ("Allowed" if is_allowed(user.id) else "Blocked")
    mine = sum(1 for d in temp_emails.values() if d.get("created_by") == user.id)
    uname = esc("@" + user.username) if user.username else "—"
    text = (
        f"👤 <b>My Profile</b>\n\n"
        f"• <b>Name:</b> {esc(user.full_name or '—')}\n"
        f"• <b>Username:</b> {uname}\n"
        f"• <b>User ID:</b> <code>{user.id}</code>\n"
        f"• <b>Role:</b> {role}\n"
        f"• <b>My Mailboxes:</b> {mine}"
    )
    await update.message.reply_text(text, parse_mode='HTML')


async def copy_id_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    upsert_user(user.id, user.username, user.full_name)
    await update.message.reply_text(
        f"🆔 <b>Your Telegram ID:</b> <code>{user.id}</code>",
        parse_mode='HTML',
    )


async def about_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    upsert_user(user.id, user.username, user.full_name)
    text = (
        f"🤖 <b>Temp Mail Bot</b>\n\n"
        f"• <b>Version:</b> 3.1\n"
        f"• <b>Providers:</b> {len(PROVIDERS)}\n"
        f"• <b>Domains:</b> {len(_get_domains())}\n"
        f"• <b>Features:</b> Instant OTP detection, inline links, on-demand .txt &amp; HTML export"
    )
    await update.message.reply_text(text, parse_mode='HTML')


async def inbox_check_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    upsert_user(user.id, user.username, user.full_name)

    if not is_allowed(user.id):
        await update.message.reply_text(unauthorized_text(), parse_mode='HTML')
        return

    visible = (
        list(temp_emails.items())
        if is_admin(user.id)
        else [(eid, d) for eid, d in temp_emails.items() if d.get("created_by") == user.id]
    )

    if not visible:
        await update.message.reply_text(
            "📭 <b>No active mailboxes found.</b>\n\nTap <b>Generate Email</b> or use /create to create one.",
            parse_mode='HTML',
            reply_markup=InlineKeyboardMarkup(
                [[B("Generate Email", cb="cmd:create", icon="rocket", style=SUCCESS)]]
            ),
        )
        return

    if len(visible) == 1:
        await show_email_card(user.id, visible[0][0], context.bot)
        return

    kb = []
    title = "All Active Mailboxes" if is_admin(user.id) else "Your Mailboxes"
    lines = [
        f"📥 <b>{title}</b> ({len(visible)})",
        "Select a mailbox below to open its inbox:",
        "",
    ]
    for eid, d in visible[:20]:
        addr = d.get("email", "—")
        lines.append(f"• <code>{esc(addr)}</code> (ID: <code>{esc(eid)}</code>)")
        kb.append([B(addr[:40], cb=f"mail:{eid}", icon="mail", style=PRIMARY)])

    await update.message.reply_text(
        "\n".join(lines),
        parse_mode='HTML',
        reply_markup=InlineKeyboardMarkup(kb),
    )


async def admin_panel_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    upsert_user(user.id, user.username, user.full_name)
    if not is_admin(user.id):
        await update.message.reply_text(unauthorized_text(), parse_mode='HTML')
        return
    await update.message.reply_text(admin_panel_html(), parse_mode='HTML',
                                    reply_markup=build_reply_keyboard(user.id))


def _get_domains():
    """All domains, cached 10 min. Provider names stay hidden."""
    now = time.time()
    if DOMAINS_CACHE["rows"] and now - DOMAINS_CACHE["ts"] < 600:
        return DOMAINS_CACHE["rows"]
    try:
        rows = all_domains()
    except Exception as e:
        print(f"domain fetch error: {e}")
        rows = []
    if rows:
        DOMAINS_CACHE["rows"] = rows
        DOMAINS_CACHE["ts"] = now
    return DOMAINS_CACHE["rows"]


def build_domain_keyboard(page: int = 0):
    rows = _get_domains()
    total = len(rows)
    pages = max(1, (total + DOMAIN_PER_PAGE - 1) // DOMAIN_PER_PAGE)
    page = max(0, min(int(page or 0), pages - 1))
    start = page * DOMAIN_PER_PAGE
    chunk = rows[start:start + DOMAIN_PER_PAGE]

    kb, pair = [], []
    marked_map = db_get_domain_statuses()
    for i, r in enumerate(chunk):
        idx = start + i
        dom_name = r["domain"]
        is_ok = marked_map.get(dom_name.lower(), True)
        prefix_tick = "✅" if is_ok else "❌"
        pair.append(B(f"{prefix_tick} @{dom_name}", cb="dom:" + dom_name,
                      icon="check" if is_ok else "cross",
                      style=SUCCESS if is_ok else DANGER))
        if len(pair) == 2:
            kb.append(pair)
            pair = []
    if pair:
        kb.append(pair)

    nav = []
    if page > 0:
        nav.append(B("Prev", cb=f"domp:{page-1}", icon="wave", style=PRIMARY))
    if page < pages - 1:
        nav.append(B("Next", cb=f"domp:{page+1}", icon="rocket", style=SUCCESS))
    if nav:
        kb.append(nav)

    kb.append([B("Back to Menu", cb="home", icon="cross", style=DANGER)])
    return InlineKeyboardMarkup(kb), page, pages, total


def domain_picker_text(page: int, pages: int, total: int) -> str:
    return (
        f"🌐 <b>Choose a Domain</b>\n"
        f"Page <b>{page + 1}/{pages}</b> • <b>{total}</b> domains available\n\n"
        f"<i>Tap a domain below to continue:</i>"
    )


def build_name_keyboard(domain: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [B("Random Name", cb=f"newrand:{domain}", icon="slot", style=SUCCESS),
         B("Custom Name", cb=f"newcustom:{domain}", icon="gear", style=PRIMARY)],
        [B("Change Domain", cb="cmd:create", icon="globe", style=PRIMARY),
         B("Home", cb="home", icon="cross", style=DANGER)],
    ])


def name_picker_text(domain: str) -> str:
    return (
        f"⭐ <b>Domain Selected:</b> <code>@{esc(domain)}</code>\n\n"
        f"• <b>Random Name</b> — Generate a random address automatically\n"
        f"• <b>Custom Name</b> — Enter your own username\n\n"
        f"<i>Choose an option below:</i>"
    )


async def show_domain_picker(update, context, edit=False, page=0):
    kb, page, pages, total = build_domain_keyboard(page)
    text = domain_picker_text(page, pages, total)
    if edit:
        try:
            await update.callback_query.edit_message_text(
                text, parse_mode='HTML', reply_markup=kb)
            return
        except Exception:
            pass
    user = update.effective_user
    await context.bot.send_message(chat_id=user.id, text=text,
                                   parse_mode='HTML', reply_markup=kb)


# ── /create ───────────────────────────────────────────────────
async def create_email(update: Update, context: ContextTypes.DEFAULT_TYPE, domain=None):
    user = update.effective_user
    upsert_user(user.id, user.username, user.full_name)

    if not is_allowed(user.id):
        await update.message.reply_text(unauthorized_text(), parse_mode='HTML')
        return

    custom = " ".join(context.args).strip() if context.args else None

    # No name and no domain given -> let the user pick a domain first
    if not custom and not domain:
        await show_domain_picker(update, context)
        return

    if domain and not custom:
        custom = None  # random name on the chosen domain

    msg = await update.message.reply_text(
        f"⏳ Creating <code>{esc(custom)}</code>..." if custom else "⏳ Creating temp email...",
        parse_mode='HTML',
    )

    try:
        mbx = await asyncio.to_thread(create_mailbox, custom, None, domain)
    except ValueError as e:
        rows = []
        if custom:
            safe_name = sanitize_prefix(custom)[:20]
            if safe_name:
                rows.append([B("Retry Same Name", cb=f"retry:{safe_name}",
                               icon="refresh", style=PRIMARY)])
        rows.append([B("Try Another Name", cb="ask:custom", icon="gear", style=PRIMARY),
                     B("Random Email", cb="cmd:create", icon="slot", style=SUCCESS)])
        await msg.edit_text(f"❌ {e}", parse_mode='HTML',
                            reply_markup=InlineKeyboardMarkup(rows))
        return

    if mbx and mbx.get("email"):
        email    = mbx["email"]
        token    = mbx.get("token", "")
        password = mbx.get("password", "")
        provider = mbx.get("provider", "mailtm")
        meta     = mbx.get("meta", {})
        email_id = generate_random_string(8)
        created  = now_ist()

        temp_emails[email_id] = {
            "email": email, "token": token, "password": password,
            "created": created, "created_by": user.id,
            "provider": provider, "meta": meta,
        }
        db_save_email(email_id, email, token, password, created, user.id, provider, meta)
        asyncio.create_task(monitor_email(email, token, context.bot, user.id, provider, meta))

        pw_line = f"\n🔑 Password: <code>{password}</code>" if password else ""
        await msg.edit_text(
            f"✅ <b>Temp Email Created!</b>\n\n"
            f"📧 <code>{email}</code>\n"
            f"🆔 <code>{email_id}</code>{pw_line}",
            parse_mode='HTML',
            reply_markup=InlineKeyboardMarkup([
                [B("Open Inbox", cb=f"mail:{email_id}", icon="mail", style=SUCCESS)],
                [B("Create Another", cb="cmd:create", icon="rocket", style=SUCCESS),
                 B("Custom Name", cb="ask:custom", icon="gear", style=PRIMARY)],
            ]),
        )
    else:
        await msg.edit_text(
            "❌ Email create nahi hui. Server busy ho sakta hai — "
            "thodi der baad retry karein.",
            reply_markup=InlineKeyboardMarkup([
                [B("Retry", cb="cmd:create", icon="refresh", style=PRIMARY)],
                [B("Custom Name", cb="ask:custom", icon="gear", style=PRIMARY)],
            ]),
        )


# ── /list ─────────────────────────────────────────────────────
async def list_emails(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """My Emails: sirf is user ki apni inboxes, ek hi menu me inline buttons."""
    user = update.effective_user
    upsert_user(user.id, user.username, user.full_name)

    if not is_allowed(user.id):
        await update.message.reply_text(unauthorized_text(), parse_mode='HTML')
        return

    mine = [(eid, d) for eid, d in temp_emails.items()
            if d.get("created_by") == user.id]

    if not mine:
        await update.message.reply_text(
            "📭 <b>My Mailboxes</b>\n\nYou do not have any active mailboxes yet.\nTap below to generate one:",
            parse_mode='HTML',
            reply_markup=InlineKeyboardMarkup(
                [[B("Generate Email", cb="cmd:create", icon="rocket", style=SUCCESS)]]),
        )
        return

    rows = []
    lines = [f"📬 <b>My Mailboxes</b> ({len(mine)})", ""]
    for eid, d in mine[:20]:
        addr = d.get("email", "—")
        lines.append(f"• <code>{esc(addr)}</code> — ID: <code>{esc(eid)}</code>")
        label = addr if len(addr) <= 40 else addr[:39] + "…"
        rows.append([B(label, cb=f"mail:{eid}", icon="mail", style=PRIMARY)])

    rows.append([B("Refresh", cb="cmd:list", icon="refresh", style=PRIMARY),
                 B("Generate New", cb="cmd:create", icon="rocket", style=SUCCESS)])
    if is_admin(user.id):
        rows.append([B("All Users Mailboxes", cb="allmail", icon="users", style=DANGER)])

    lines.append("")
    lines.append("<i>Select a mailbox below to open its inbox:</i>")
    await update.message.reply_text("\n".join(lines), parse_mode='HTML',
                                    reply_markup=InlineKeyboardMarkup(rows))


async def all_emails_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Admin only: sab users ki emails, ek menu me."""
    user = update.effective_user
    if not is_admin(user.id):
        await update.message.reply_text(unauthorized_text(), parse_mode='HTML')
        return
    if not temp_emails:
        await update.message.reply_text("\U0001F4ED Koi active email nahi.",
                                        parse_mode='HTML')
        return
    rows = []
    for eid, d in list(temp_emails.items())[:30]:
        addr = d.get("email", "\u2014")
        label = addr if len(addr) <= 38 else addr[:37] + "\u2026"
        rows.append([B(label, cb=f"mail:{eid}", icon="mail", style=PRIMARY)])
    rows.append([B("Back", cb="cmd:list", icon="cross", style=DANGER)])
    html = (hero("All Emails", "Sab users ki <b>" + str(len(temp_emails))
                     + "</b> inboxes", "users")
            + note("Kisi bhi email par tap karein \U0001F447"))
    await update.message.reply_text(html, parse_mode='HTML',
                                    reply_markup=InlineKeyboardMarkup(rows))


# ── /delete ───────────────────────────────────────────────────
async def delete_email(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    upsert_user(user.id, user.username, user.full_name)

    if not is_allowed(user.id):
        await update.message.reply_text(unauthorized_text(), parse_mode='HTML')
        return

    if not context.args:
        await update.message.reply_text("ℹ️ <b>Usage:</b> <code>/delete &lt;id&gt;</code>", parse_mode='HTML')
        return

    email_id = context.args[0]
    if email_id in temp_emails and _owns_email(user.id, email_id):
        del temp_emails[email_id]
        db_delete_email(email_id)
        await update.message.reply_text(f"✅ Deleted mailbox <code>{esc(email_id)}</code>", parse_mode='HTML')
    else:
        await update.message.reply_text("❌ Mailbox ID not found or access denied.", parse_mode='HTML')


# ── /delall ───────────────────────────────────────────────────
async def delete_all(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    upsert_user(user.id, user.username, user.full_name)

    if not is_allowed(user.id):
        await update.message.reply_text(unauthorized_text(), parse_mode='HTML')
        return

    if is_admin(user.id):
        temp_emails.clear()
        db_delete_all_emails()
        await update.message.reply_text("🔥 <b>All mailboxes have been deleted.</b>", parse_mode='HTML')
    else:
        to_del = [eid for eid, d in temp_emails.items() if d.get("created_by") == user.id]
        for eid in to_del:
            del temp_emails[eid]
            db_delete_email(eid)
        await update.message.reply_text(f"🔥 <b>Deleted {len(to_del)} of your mailbox(es).</b>", parse_mode='HTML')


# ── /stats ────────────────────────────────────────────────────
async def stats_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    upsert_user(user.id, user.username, user.full_name)

    if not is_allowed(user.id):
        await update.message.reply_text(unauthorized_text(), parse_mode='HTML')
        return

    with get_db() as conn:
        total_ever  = conn.execute("SELECT COUNT(*) FROM emails").fetchone()[0]
        total_msgs  = conn.execute("SELECT COUNT(*) FROM received_messages").fetchone()[0]
        total_users = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
        total_otps  = conn.execute("SELECT COUNT(*) FROM received_messages WHERE otp IS NOT NULL").fetchone()[0]
        total_allow = conn.execute("SELECT COUNT(*) FROM allowed_users").fetchone()[0]

    _otp_pct = int((total_otps * 100 / total_msgs)) if total_msgs else 0
    _html = (hero("Statistics", "Live usage overview", "stats")
             + kv_table([
                 ("Active emails", "<code>" + str(len(temp_emails)) + "</code>"),
                 ("Total emails ever", "<code>" + str(total_ever) + "</code>"),
                 ("Messages received", "<code>" + str(total_msgs) + "</code>"),
                 ("OTPs captured", "<code>" + str(total_otps) + "</code>"),
                 ("Unique users", "<code>" + str(total_users) + "</code>"),
                 ("Allowed users", "<code>" + str(total_allow) + "</code>"),
             ], ("Metric", "Value"))
             + sec("OTP Hit Rate", "bolt")
             + "<p><code>" + pbar(_otp_pct) + "</code> <b>"
             + str(_otp_pct) + "%</b></p>")
    await update.message.reply_text(_html, parse_mode='HTML')


# ── /admins ───────────────────────────────────────────────────
async def admins_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    upsert_user(user.id, user.username, user.full_name)

    if not is_admin(user.id):
        await update.message.reply_text(unauthorized_text(), parse_mode='HTML')
        return

    _rows = [(str(i + 1), "<code>" + str(aid) + "</code>")
             for i, aid in enumerate(ADMIN_IDS)]
    _html = (hero("Admins", "Hardcoded owner access", "crown")
             + grid_table(["#", "User ID"], _rows)
             + note("Ye IDs hamesha admin rahengi."))
    await update.message.reply_text(_html, parse_mode='HTML')


# ── /broadcast ───────────────────────────────────────────────
async def broadcast_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    upsert_user(user.id, user.username, user.full_name)
    if not is_admin(user.id):
        await update.message.reply_text(unauthorized_text(), parse_mode='HTML')
        return

    text = " ".join(context.args).strip() if context.args else ""
    if not text:
        PENDING[user.id] = "broadcast"
        m = await update.message.reply_text(
            "📢 <b>Broadcast</b>\n\n"
            "Ab jo message bhejenge wo <b>saare users</b> ko jayega.\n"
            "HTML allowed hai. Cancel: /cancel",
            parse_mode='HTML')
        PENDING_PROMPT[user.id] = getattr(m, "message_id", None)
        PENDING_BROADCAST[user.id] = getattr(m, "message_id", None)
        return

    await _do_broadcast(context.bot, user.id, text)


def _tg(method, payload, timeout=60):
    """Raw Bot API call (used for copy/forward so messages stay 100% identical)."""
    try:
        r = requests.post(f"{API}/{method}", json=payload, timeout=timeout)
        d = r.json()
        if d.get("ok"):
            return d.get("result")
        print(f"{method} failed: {str(d.get('description'))[:160]}")
    except Exception as e:
        print(f"{method} error: {e}")
    return None


async def _do_broadcast(bot, admin_id: int, text: str = None,
                        src_chat=None, src_mid=None):
    """Broadcast EXACTLY like the reference bot: copyMessage (fallback forward,
    fallback plain text) so premium emoji / formatting / media / buttons stay
    byte-for-byte identical to what the admin sent."""
    users = db_get_all_users()
    sent = failed = 0
    for u in users:
        uid = u["user_id"]
        if is_banned(uid):
            continue
        ok = False
        if src_mid:
            res = await asyncio.to_thread(
                _tg, "copyMessage",
                {"chat_id": uid, "from_chat_id": src_chat, "message_id": src_mid})
            if not res:
                res = await asyncio.to_thread(
                    _tg, "forwardMessage",
                    {"chat_id": uid, "from_chat_id": src_chat, "message_id": src_mid})
            ok = bool(res)
        if not ok and text:
            try:
                await bot.send_message(chat_id=uid, text=text, parse_mode='HTML')
                ok = True
            except Exception:
                ok = False
        if ok:
            sent += 1
        else:
            failed += 1
        await asyncio.sleep(0.05)

    html = (hero("Broadcast Done", "Message sabko bhej diya", "check")
            + kv_table([("Delivered", str(sent)), ("Failed", str(failed))],
                           head=["Result", "Count"])
            + note("Message bilkul waisa hi gaya jaisa aapne bheja \u2014 "
                       "premium emoji, formatting, media aur buttons intact."))
    await bot.send_message(chat_id=admin_id, text=html, parse_mode='HTML')


# ── /ban & /unban ────────────────────────────────────────────
async def ban_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    upsert_user(user.id, user.username, user.full_name)
    if not is_admin(user.id):
        await update.message.reply_text(unauthorized_text(), parse_mode='HTML')
        return

    if not context.args:
        PENDING[user.id] = "ban"
        m = await update.message.reply_text(
            "🚫 <b>Ban User</b>\n\nTelegram user ID bhejein.", parse_mode='HTML')
        PENDING_PROMPT[user.id] = getattr(m, "message_id", None)
        return

    await _do_ban(update, context, context.args[0])


async def _do_ban(update, context, raw):
    user = update.effective_user
    try:
        target = int(str(raw).strip())
    except ValueError:
        await update.message.reply_text("❌ Valid user ID bhejein.", parse_mode='HTML')
        return
    if is_admin(target):
        await update.message.reply_text("👑 Admin ko ban nahi kar sakte.", parse_mode='HTML')
        return
    db_ban_user(target, user.id)
    await update.message.reply_text(
        f"🚫 User <code>{target}</code> <b>banned</b>.", parse_mode='HTML')
    try:
        await context.bot.send_message(
            chat_id=target, text="🚫 <b>You are banned</b> from using this bot.",
            parse_mode='HTML')
    except Exception:
        pass


async def unban_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    upsert_user(user.id, user.username, user.full_name)
    if not is_admin(user.id):
        await update.message.reply_text(unauthorized_text(), parse_mode='HTML')
        return

    if not context.args:
        PENDING[user.id] = "unban"
        m = await update.message.reply_text(
            "✅ <b>Unban User</b>\n\nTelegram user ID bhejein.", parse_mode='HTML')
        PENDING_PROMPT[user.id] = getattr(m, "message_id", None)
        return

    try:
        target = int(str(context.args[0]).strip())
    except ValueError:
        await update.message.reply_text("❌ Valid user ID bhejein.", parse_mode='HTML')
        return
    ok = db_unban_user(target)
    await update.message.reply_text(
        f"{'✅' if ok else 'ℹ️'} User <code>{target}</code> "
        f"{'unbanned' if ok else 'ban list me nahi tha'}.", parse_mode='HTML')


async def banned_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if not is_admin(user.id):
        await update.message.reply_text(unauthorized_text(), parse_mode='HTML')
        return
    rows = db_get_banned()
    if not rows:
        await update.message.reply_text("✅ Koi banned user nahi.", parse_mode='HTML')
        return
    _rows = [("<code>" + str(r["user_id"]) + "</code>",
              esc(str(r["banned_at"])[:19]),
              esc(str(r["reason"] or "\u2014")[:24])) for r in rows[:50]]
    _html = (hero("Banned Users", "Total <b>" + str(len(rows)) + "</b> banned",
                      "shield")
             + grid_table(["User ID", "Banned at", "Reason"], _rows)
             + note("Unban ke liye <code>/unban &lt;id&gt;</code> bhejein."))
    await update.message.reply_text(_html, parse_mode='HTML')


# ── /addchannel & /channels ──────────────────────────────────
async def addchannel_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    upsert_user(user.id, user.username, user.full_name)
    if not is_admin(user.id):
        await update.message.reply_text(unauthorized_text(), parse_mode='HTML')
        return

    if not context.args:
        PENDING[user.id] = "addchannel"
        m = await update.message.reply_text(
            "🔗 <b>Add Force-Join Channel</b>\n\n"
            "Channel ka <code>@username</code> ya <code>-100...</code> ID bhejein.\n"
            "<i>Bot us channel me admin hona chahiye.</i>", parse_mode='HTML')
        PENDING_PROMPT[user.id] = getattr(m, "message_id", None)
        return

    await _do_addchannel(update, context, context.args[0])


async def _do_addchannel(update, context, raw):
    user = update.effective_user
    raw = str(raw).strip()
    try:
        chat = await context.bot.get_chat(raw)
    except Exception as e:
        await update.message.reply_text(
            f"❌ Channel nahi mila: <code>{esc(e)}</code>\n"
            "Bot ko channel me admin banayein, phir try karein.", parse_mode='HTML')
        return

    chat_id = str(getattr(chat, "id", raw))
    title = getattr(chat, "title", None) or getattr(chat, "username", None) or chat_id
    username = getattr(chat, "username", None)
    link = f"https://t.me/{username}" if username else getattr(chat, "invite_link", None)
    if not link:
        try:
            link = await context.bot.export_chat_invite_link(chat_id)
        except Exception:
            link = None

    db_add_channel(chat_id, title, link, user.id)
    await update.message.reply_text(
        f"✅ <b>Channel added</b>\n\n"
        f"📛 {esc(title)}\n🆔 <code>{chat_id}</code>\n"
        f"🔗 {esc(link or 'no link')}", parse_mode='HTML')


async def channels_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if not is_admin(user.id):
        await update.message.reply_text(unauthorized_text(), parse_mode='HTML')
        return
    rows = db_get_channels(active_only=False)
    if not rows:
        await update.message.reply_text(
            "ℹ️ Koi force-join channel nahi.\n/addchannel se add karein.", parse_mode='HTML')
        return
    kb = []
    _rows = []
    for r in rows:
        _rows.append(("<b>" + esc(str(r["title"] or r["chat_id"])) + "</b>",
                      "<code>" + str(r["chat_id"]) + "</code>",
                      "\u2705 Active" if r["active"] else "\u26d4 Off"))
        kb.append([B(f"Remove {r['title'] or r['chat_id']}"[:26],
                     cb=f"rmchan:{r['chat_id']}", icon="cross", style=DANGER)])
    kb.append([B("Add Channel", cb="ask:addchannel", icon="link", style=SUCCESS)])
    _html = (hero("Force-Join Channels",
                      "Total <b>" + str(len(rows)) + "</b> channels", "link")
             + grid_table(["Channel", "Chat ID", "Status"], _rows)
             + note("User ko bot use karne se pehle in channels me join karna hoga."))
    await update.message.reply_text(_html, parse_mode='HTML',
                                    reply_markup=InlineKeyboardMarkup(kb))


# ── /domain ─────────────────────────────────────────────────
async def domain_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    upsert_user(user.id, user.username, user.full_name)

    if not is_allowed(user.id):
        await update.message.reply_text(unauthorized_text(), parse_mode='HTML')
        return

    try:
        rows = await asyncio.to_thread(all_domains)
    except Exception as e:
        print(f"domain list error: {e}")
        rows = []

    if not rows:
        await update.message.reply_text("⚠️ Domain fetch nahi hua — dobara try karein.", parse_mode='HTML')
        return

    marked_map = db_get_domain_statuses()
    lines = ["🌐 <b>Available Domains</b>", ""]
    for r in rows:
        d_low = r["domain"].lower()
        is_ok = marked_map.get(d_low, True)
        mark_sym = "✅" if is_ok else "❌"
        lines.append(f"{mark_sym} <code>@{esc(r['domain'])}</code>")
    lines.append("")
    lines.append(f"✨ <b>Total: {len(rows)} domains</b>")
    lines.append("")
    lines.append("➕ <b>Create:</b> /create — domain khud chunein")

    text = "\n".join(lines)
    if len(text) > 3900:
        text = text[:3880] + "\n<i>…truncated</i>"

    await update.message.reply_text(
        text,
        parse_mode='HTML',
        reply_markup=InlineKeyboardMarkup([
            [B("Create Custom Email", cb="ask:custom", icon="gear", style=PRIMARY)],
            [B("Random Email", cb="cmd:create", icon="slot", style=SUCCESS)],
            [B("Back to Menu", cb="home", icon="wave", style=PRIMARY)],
        ]),
    )


# ── /history ──────────────────────────────────────────────────
async def history_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    upsert_user(user.id, user.username, user.full_name)

    if not is_allowed(user.id):
        await update.message.reply_text(unauthorized_text(), parse_mode='HTML')
        return

    if not context.args:
        await update.message.reply_text("ℹ️ <b>Usage:</b> <code>/history &lt;email_id&gt;</code>", parse_mode='HTML')
        return

    email_id = context.args[0]
    if not _owns_email(user.id, email_id):
        await update.message.reply_text("❌ Mailbox not found or access denied.", parse_mode='HTML')
        return

    rows = db_get_messages_for_email(email_id)

    if not rows:
        await update.message.reply_text(
            f"📭 No messages stored for <code>{email_id}</code>", parse_mode='HTML'
        )
        return

    text = f"📨 <b>Messages for</b> <code>{email_id}</code>:\n\n"
    for row in rows[:10]:
        otp_part = f"\n🔐 OTP: <code>{row['otp']}</code>" if row['otp'] else ""
        text += (
            f"👤 From: {md_escape(row['from_addr'], 60)}\n"
            f"📌 Subject: {md_escape(row['subject'], 90)}\n"
            f"📅 {esc(to_ist(row['received_at']))}"
            f"{otp_part}\n"
            f"──────────────\n"
        )

    await update.message.reply_text(text[:3900], parse_mode='HTML')


# ==================== MAIN ====================

# ── /providercheck (admin only) ───────────────────────────────
async def providercheck_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Admin-only: check every domain per provider and let admin mark status for users."""
    user = update.effective_user
    upsert_user(user.id, user.username, user.full_name)

    if not is_admin(user.id):
        await update.message.reply_text(unauthorized_text(), parse_mode='HTML')
        return

    status_msg = await update.message.reply_text(
        "☑️ Checking all domains across all providers...", parse_mode='HTML'
    )

    try:
        results = await asyncio.to_thread(_run_full_domain_health_check)
        LAST_PROVIDER_CHECK[user.id] = {"results": results, "ts": time.time()}
        report = _format_providercheck_report(results)
        kb = _build_providercheck_mark_keyboard(user.id)
        if len(report) > 3950:
            report = report[:3930] + "\n<i>…truncated</i>"
        try:
            await status_msg.edit_text(report, parse_mode='HTML', reply_markup=kb)
        except Exception:
            await update.message.reply_text(report, parse_mode='HTML', reply_markup=kb)
    except Exception as exc:
        err_text = f"❌ Provider check failed: <code>{esc(type(exc).__name__)}: {esc(str(exc)[:120])}</code>"
        try:
            await status_msg.edit_text(err_text, parse_mode='HTML')
        except Exception:
            await update.message.reply_text(err_text, parse_mode='HTML')



# ── Domain status persistence & health check helpers ──────────
LAST_PROVIDER_CHECK = {}  # user_id -> { "results": [ {provider, label, domain, sample_email, ok, reason} ], "ts": float }
PENDING_DOMAIN_MARK = {}  # user_id -> { "mode": "toggle_list" | "text_input", "msg_id": int | None }


def db_set_domain_status(domain: str, provider: str, working: bool):
    dom = (domain or "").strip().lower()
    if not dom:
        return
    now = now_ist()
    with get_db() as conn:
        conn.execute(
            """
            INSERT INTO domain_status (domain, provider, working, updated_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(domain) DO UPDATE SET
                provider   = excluded.provider,
                working    = excluded.working,
                updated_at = excluded.updated_at
            """,
            (dom, provider or "unknown", 1 if working else 0, now),
        )


def db_set_many_domain_statuses(items):
    """items: iterable of (domain, provider, working_bool)"""
    now = now_ist()
    with get_db() as conn:
        for dom, prov, ok in items:
            d = (dom or "").strip().lower()
            if not d:
                continue
            conn.execute(
                """
                INSERT INTO domain_status (domain, provider, working, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(domain) DO UPDATE SET
                    provider   = excluded.provider,
                    working    = excluded.working,
                    updated_at = excluded.updated_at
                """,
                (d, prov or "unknown", 1 if ok else 0, now),
            )


def db_get_domain_statuses() -> dict:
    """Return {domain_lower: bool(working)} for explicitly marked/checked domains."""
    out = {}
    try:
        with get_db(track=False) as conn:
            rows = conn.execute("SELECT domain, working FROM domain_status").fetchall()
        for r in rows:
            out[(r["domain"] or "").strip().lower()] = bool(r["working"])
    except Exception as e:
        print(f"db_get_domain_statuses error: {e}")
    return out


def is_domain_working(domain: str) -> bool:
    """True if domain is marked working (or not yet marked inactive)."""
    dom = (domain or "").strip().lower()
    if not dom:
        return True
    statuses = db_get_domain_statuses()
    if dom in statuses:
        return statuses[dom]
    return True


def _run_full_domain_health_check():
    """Test every domain for every provider in PROVIDERS and return structured results."""
    results = []
    run_tag = int(time.time()) % 100000

    for p_idx, (key, provider) in enumerate(PROVIDERS.items()):
        label = provider.get("label") or key
        try:
            domains = provider["domains"]() or []
        except Exception as exc:
            results.append({
                "provider": key,
                "label": label,
                "domain": f"{key}-domains",
                "sample_email": f"check{run_tag}{p_idx}@{key}",
                "ok": False,
                "reason": f"domains: {type(exc).__name__}",
            })
            continue

        if not domains:
            results.append({
                "provider": key,
                "label": label,
                "domain": f"{key}-empty",
                "sample_email": f"check{run_tag}{p_idx}@{key}",
                "ok": False,
                "reason": "no domains returned",
            })
            continue

        for d_idx, dom in enumerate(domains):
            clean_dom = str(dom).strip().lower()
            sample_local = f"chk{run_tag}{p_idx}{d_idx}"
            sample_email = f"{sample_local}@{clean_dom}"
            ok = False
            reason = ""

            try:
                mb = provider["create"](sample_local, clean_dom)
                created_email = (mb or {}).get("email") or sample_email
                sample_email = created_email
                msgs = provider["messages"](mb)
                if isinstance(msgs, list):
                    ok = True
                else:
                    ok = False
                    reason = "invalid inbox response"
            except Exception as exc:
                ok = False
                reason = f"{type(exc).__name__}: {str(exc)[:60]}"

            results.append({
                "provider": key,
                "label": label,
                "domain": clean_dom,
                "sample_email": sample_email,
                "ok": ok,
                "reason": reason,
            })

    return results


def _format_providercheck_report(results, marked_map=None) -> str:
    """Format grouped provider checklist with sample email + ✅ / ❌ tickbox style."""
    if marked_map is None:
        marked_map = db_get_domain_statuses()

    grouped = {}
    order = []
    for item in results:
        key = item["provider"]
        if key not in grouped:
            grouped[key] = {"label": item["label"], "items": []}
            order.append(key)
        grouped[key]["items"].append(item)

    blocks = ["☑️ <b>Provider &amp; Domain Health Check</b>\n"]
    total_ok = 0
    total_all = len(results)

    for key in order:
        grp = grouped[key]
        lines = [f"<b>{esc(grp['label'])} :</b>"]
        for it in grp["items"]:
            dom = it["domain"]
            sample_addr = it["sample_email"]
            eff_ok = marked_map.get(dom, it["ok"])
            tick = "✅" if eff_ok else "❌"
            if eff_ok:
                total_ok += 1
            lines.append(f"•<code>{esc(sample_addr)}</code>{tick}")
        blocks.append("\n".join(lines))

    blocks.append(
        f"\n📊 <b>Summary:</b> <code>{total_ok}/{total_all}</code> active domains\n"
        f"👇 <i>Mark domains for users below:</i>"
    )
    return "\n\n".join(blocks)


def _build_providercheck_mark_keyboard(user_id: int):
    """Build inline buttons to apply check results or toggle individual domains."""
    rec = LAST_PROVIDER_CHECK.get(user_id) or {}
    items = rec.get("results") or []
    marked = db_get_domain_statuses()

    rows = [
        [
            B("Apply All Checked", cb="pchk:apply_all", icon="check", style=SUCCESS),
            B("Mark All ❌ Off", cb="pchk:all_off", icon="cross", style=DANGER),
        ],
        [
            B("Mark All ✅ On", cb="pchk:all_on", icon="sparkles", style=PRIMARY),
            B("Custom Mark", cb="pchk:custom_text", icon="gear", style=PRIMARY),
        ],
    ]

    pair = []
    for idx, it in enumerate(items[:20]):
        dom = it["domain"]
        cur_ok = marked.get(dom, it["ok"])
        badge = "✅" if cur_ok else "❌"
        short_dom = dom if len(dom) <= 18 else dom[:17] + "…"
        pair.append(
            B(
                f"{badge} {short_dom}",
                cb=f"pchk:toggle:{idx}",
                style=SUCCESS if cur_ok else DANGER,
            )
        )
        if len(pair) == 2:
            rows.append(pair)
            pair = []
    if pair:
        rows.append(pair)

    rows.append([B("Done & Preview /domain", cb="cmd:domain", icon="globe", style=PRIMARY)])
    return InlineKeyboardMarkup(rows)



def _ptb_main():
    print("=" * 40)
    print("🤖 Temp Mail Bot Starting...")
    print("=" * 40)

    init_db()

    # Every HTML message/caption now gets premium (custom) emojis automatically
    patch_bot(Bot)

    global temp_emails
    temp_emails = db_load_active_emails()
    print(f"✅ Loaded {len(temp_emails)} active email(s) from database.")
    print(f"✅ Admins: {ADMIN_IDS}")
    print("=" * 40)

    app = (Application.builder()
           .token(BOT_TOKEN)
           .connect_timeout(30)
           .read_timeout(30)
           .write_timeout(30)
           .pool_timeout(10)
           .get_updates_read_timeout(40)
           .build())

    app.add_handler(CommandHandler("start",   start))
    app.add_handler(CommandHandler("allow",   allow_user_cmd))
    app.add_handler(CommandHandler("revoke",  revoke_user_cmd))
    app.add_handler(CommandHandler("allowed", allowed_cmd))
    app.add_handler(CommandHandler("logs",    logs_cmd))
    app.add_handler(CommandHandler("create",  create_email))
    app.add_handler(CommandHandler("list",    list_emails))
    app.add_handler(CommandHandler("delete",  delete_email))
    app.add_handler(CommandHandler("delall",  delete_all))
    app.add_handler(CommandHandler("stats",   stats_cmd))
    app.add_handler(CommandHandler("admins",  admins_cmd))
    app.add_handler(CommandHandler("history", history_cmd))
    app.add_handler(CommandHandler("menu",    menu_cmd))
    app.add_handler(CommandHandler("domain",  domain_cmd))
    app.add_handler(CommandHandler("inbox",   inbox_check_cmd))
    app.add_handler(CommandHandler("help",    help_cmd))
    app.add_handler(CommandHandler("ping",    ping_cmd))
    app.add_handler(CommandHandler("myinfo",  myinfo_cmd))
    app.add_handler(CommandHandler("about",   about_cmd))
    app.add_handler(CommandHandler("admin",       admin_panel_cmd))
    app.add_handler(CommandHandler("maintenance", maintenance_cmd))
    app.add_handler(CommandHandler("exportjson",  export_json_cmd))
    app.add_handler(CommandHandler("providercheck", providercheck_cmd))

    # ── Inline button support ──
    app.add_handler(CallbackQueryHandler(button_handler))
    # Text typed after pressing a button that needs an argument
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, text_input_handler))

    async def post_init(application):
        for email_id, data in temp_emails.items():
            print(f"▶ Resuming monitor for {data['email']}")
            asyncio.create_task(
                monitor_email(
                    data["email"], data["token"], application.bot, data["created_by"],
                    data.get("provider", "mailtm"), data.get("meta", {}),
                )
            )

    app.post_init = post_init

    print("✅ Bot running!")
    _run_app(app)


async def _run_app_async(app):
    """Start the app with flood-control retries (Telegram 429 on startup)."""
    from telegram.error import RetryAfter, Conflict

    # 1) initialize with retry
    for attempt in range(40):
        try:
            await app.initialize()
            break
        except RetryAfter as e:
            wait = int(getattr(e, "retry_after", 5)) + 2
            print(f"⏳ Telegram flood-control on startup — waiting {wait}s (attempt {attempt+1})")
            await asyncio.sleep(wait)
        except Exception as e:
            print(f"⚠️ initialize error: {e}")
            await asyncio.sleep(5)
    else:
        print("❌ Telegram ne baar baar 429 diya — token par koi aur instance chal raha hai?")
        return

    # 2) post_init (resume monitors)
    if app.post_init:
        try:
            await app.post_init(app)
        except Exception as e:
            print(f"post_init error: {e}")

    # 3) start polling
    await app.start()
    await app.updater.start_polling(drop_pending_updates=False, allowed_updates=Update.ALL_TYPES)
    print("📡 Polling started.")

    stop_event = asyncio.Event()

    def _stop(*_):
        stop_event.set()

    try:
        loop = asyncio.get_running_loop()
        import signal
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(sig, _stop)
            except NotImplementedError:
                pass
    except Exception:
        pass

    try:
        await stop_event.wait()
    except (KeyboardInterrupt, SystemExit):
        pass
    finally:
        print("🛑 Shutting down...")
        try:
            await app.updater.stop()
            await app.stop()
            await app.shutdown()
        except Exception as e:
            print(f"shutdown error: {e}")


def _run_app(app):
    """Run the async runner, retrying forever on Conflict (another instance)."""
    while True:
        try:
            asyncio.run(_run_app_async(app))
            return
        except Exception as e:
            msg = str(e)
            print(f"❌ Runtime error: {msg}")
            if "Conflict" in msg or "terminated by other" in msg:
                print("⚠️ Ye token kisi aur jagah (aapke server/PC par) already polling kar raha hai.")
                print("   Pehle wahan bot band karein, phir yahan start karein.")
                return
            print("🔁 10s baad restart...")
            time.sleep(10)


# ── /backup  (admin: push DB to GitHub right now) ─────────────────────────
async def backup_gh_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    upsert_user(user.id, user.username, user.full_name)
    if not is_admin(user.id):
        await update.message.reply_text(unauthorized_text(), parse_mode='HTML')
        return
    if not hosting.ENABLED:
        await update.message.reply_text(
            "\u26a0\ufe0f <b>GitHub backup off hai.</b>\n"
            "Render me <code>GITHUB_TOKEN</code> aur <code>GITHUB_REPO</code> set karein.",
            parse_mode='HTML')
        return
    msg = await update.message.reply_text("\u23f3 GitHub par backup ho raha hai...", parse_mode='HTML')
    ok, info = await asyncio.to_thread(hosting.backup_now, "manual")   # runs off the event loop
    text = (("\u2705 <b>Backup done</b> \u2014 " if ok else "\u274c <b>Backup failed</b> \u2014 ")
            + esc(info) + "\n<code>" + esc(hosting.status_text()) + "</code>")
    try:
        await msg.edit_text(text, parse_mode='HTML')
    except Exception:
        await update.message.reply_text(text, parse_mode='HTML')


# ==========================================================================
#  SECTION 4 / 4  --  MTProto RUNNER
# ==========================================================================

"""
MTProto runner for tempmail_bot.py  (Telethon based)
====================================================
Runs the SAME bot logic (all handlers in tempmail_bot.py) over MTProto
instead of the HTTP Bot API, so Telegram's HTTP 429 flood-control on the
sandbox IP does not block startup.

Usage:
    python3 mtproto_runner.py

Optional env:
    TG_API_ID, TG_API_HASH   (default: official Telegram Desktop pair)
"""

import asyncio
import os
import re
import sys

from telethon import TelegramClient, events
from telethon.network import ConnectionTcpFull
from telethon.tl.custom import Button
from telethon.tl.custom.message import Message as TGMessage


# ── MTProto credentials ────────────────────────────────────────────────
API_ID = int(os.getenv("TG_API_ID") or "2040")
API_HASH = os.getenv("TG_API_HASH") or "b18441a1ff607e10a989891a5462e627"
SESSION = os.getenv("TG_SESSION", "tempmail_bot_mtproto")

def _pm(mode):
    if not mode:
        return None
    return "html" if str(mode).upper() == "HTML" else str(mode).lower()


def _mode(text, parse_mode):
    """If the text carries premium tags, HTML must be on."""
    mode = _pm(parse_mode)
    if mode is None and isinstance(text, str) and ("<tg-emoji" in text or "<b>" in text):
        return "html"
    return mode


def _premium(text, parse_mode):
    """Mirror patch_bot(): turn EVERY unicode emoji into <tg-emoji>."""
    if not isinstance(text, str):
        return text
    if str(parse_mode).upper() == "HTML":
        try:
            return pr(text)
        except Exception:
            return text
    return text


def _icon_id(btn):
    """PButton stores a custom-emoji id string; TL wants an int."""
    raw = getattr(btn, "_icon", None)
    if not raw:
        return None
    try:
        return int(raw)
    except (TypeError, ValueError):
        return None


def _style(btn):
    raw = getattr(btn, "_style", None)
    if raw in ("primary", "success", "danger"):
        return raw
    return None


_BTN_MODE = [0]   # 0 = icon+style, 1 = style only, 2 = plain (auto-downgrades once)


def _mk_btn(factory, *args, icon=None, style=None, **kw):
    """Build a Telethon button. Older Telethon builds reject icon=/style=; fall back."""
    last = None
    for mode in range(_BTN_MODE[0], 3):
        extra = {}
        if mode == 0 and icon is not None:
            extra["icon"] = icon
        if mode <= 1 and style is not None:
            extra["style"] = style
        try:
            btn = factory(*args, **kw, **extra)
            _BTN_MODE[0] = mode
            return btn
        except TypeError as e:
            last = e
    raise last


def _buttons(markup):
    """InlineKeyboardMarkup OR ReplyKeyboardMarkup -> Telethon buttons."""
    if not markup:
        return None

    # ── Reply (bottom) keyboard ──
    if markup.__class__.__name__ == "ReplyKeyboardMarkup":
        rows = []
        for row in getattr(markup, "keyboard", []) or []:
            r = [_mk_btn(Button.text, getattr(b, "text", "") or "", resize=True,
                         persistent=True, icon=_icon_id(b), style=_style(b))
                 for b in row]
            if r:
                rows.append(r)
        return rows or None

    rows = []
    for row in getattr(markup, "inline_keyboard", []) or []:
        r = []
        for b in row:
            text = getattr(b, "text", "") or ""
            url = getattr(b, "url", None)
            cb = getattr(b, "callback_data", None)
            icon, style = _icon_id(b), _style(b)
            if url:
                r.append(_mk_btn(Button.url, text, url, icon=icon, style=style))
            elif cb:
                data = cb if isinstance(cb, bytes) else str(cb).encode()
                r.append(_mk_btn(Button.inline, text, data, icon=icon, style=style))
        if r:
            rows.append(r)
    return rows or None


def _peer(chat_id):
    """Accept @username, -100..., or int."""
    if isinstance(chat_id, str):
        cid = chat_id.strip()
        if cid.startswith("@"):
            return cid
        try:
            return int(cid)
        except ValueError:
            return cid
    return chat_id


class _Member:
    def __init__(self, status):
        self.status = status


class _ChatInfo:
    def __init__(self, ent):
        self.id = getattr(ent, "id", None)
        self.title = getattr(ent, "title", None)
        self.username = getattr(ent, "username", None)
        self.invite_link = None


# ── objects that mimic python-telegram-bot ─────────────────────────────
class _RichMsg:
    """Minimal stand-in for a Telethon Message returned by the rich API."""

    def __init__(self, mid):
        self.id = mid


def _is_reply_kb(markup):
    return markup is not None and markup.__class__.__name__ == "ReplyKeyboardMarkup"


class SentMessage:
    def __init__(self, bot, msg, chat_id):
        self._bot = bot
        self._msg = msg
        self.chat_id = chat_id
        self.message_id = getattr(msg, "id", None)

    async def edit_text(self, text, parse_mode=None, reply_markup=None, **kw):
        return await self._bot.edit_message_text(
            chat_id=self.chat_id, message_id=self.message_id,
            text=text, parse_mode=parse_mode, reply_markup=reply_markup,
        )

    async def delete(self):
        try:
            await self._bot.delete_message(self.chat_id, self.message_id)
        except Exception:
            pass


class BotShim:
    def __init__(self, client):
        self.client = client

    async def send_message(self, chat_id, text, parse_mode=None,
                           reply_markup=None, **kw):
        # ── RICH message path (h1-h5 / table / details / footer / buttons) ──
        if is_rich(text):
            body = _premium(text, "HTML")
            try:
                res = await asyncio.to_thread(
                    send_rich, chat_id, body, reply_markup)
            except Exception as e:
                print(f"rich send error: {e}")
                res = None
            if res:
                return SentMessage(self, _RichMsg(res.get("message_id")), chat_id)
            # fall through to plain send on failure
            text = to_plain(body)
            parse_mode = "HTML"
        m = await self.client.send_message(
            chat_id, _premium(text, parse_mode), parse_mode=_mode(text, parse_mode),
            buttons=_buttons(reply_markup), link_preview=False,
        )
        return SentMessage(self, m, chat_id)

    async def edit_message_text(self, chat_id=None, message_id=None, text=None,
                                parse_mode=None, reply_markup=None, **kw):
        if is_rich(text):
            body = _premium(text, "HTML")
            try:
                res = await asyncio.to_thread(
                    edit_rich, chat_id, message_id, body, reply_markup)
            except Exception as e:
                print(f"rich edit error: {e}")
                res = None
            if res:
                return SentMessage(self, _RichMsg(message_id), chat_id)
            text = to_plain(body)
            parse_mode = "HTML"
        m = await self.client.edit_message(
            chat_id, message_id, _premium(text, parse_mode), parse_mode=_mode(text, parse_mode),
            buttons=_buttons(reply_markup), link_preview=False,
        )
        return SentMessage(self, m, chat_id)

    async def send_document(self, chat_id, document=None, filename=None,
                            caption=None, parse_mode=None, reply_markup=None, **kw):
        """Robust: bytes/file -> BytesIO + explicit filename attribute."""
        import io
        from telethon.tl.types import DocumentAttributeFilename

        name = filename or "file.bin"
        data = None
        if isinstance(document, (bytes, bytearray)):
            data = bytes(document)
        elif hasattr(document, "read"):
            data = document.read()
            name = filename or getattr(document, "name", name)
        elif isinstance(document, str):
            if not os.path.exists(document):
                raise FileNotFoundError("document not found: " + document)
            name = filename or os.path.basename(document)
            with open(document, "rb") as fh:
                data = fh.read()
        else:
            data = bytes(document)

        buf = io.BytesIO(data)
        buf.name = name
        cap = None
        cap_pm = None
        if caption:
            if is_rich(caption):
                cap = to_plain(_premium(caption, "HTML"))
                cap_pm = "html"
            elif str(parse_mode).upper() == "HTML":
                cap = _premium(caption, "HTML")
                cap_pm = "html"
            else:
                cap = str(caption)
                cap_pm = _pm(parse_mode)
            if len(cap) > 1000:
                cap = cap[:1000] + "\u2026"
        m = await self.client.send_file(
            chat_id, buf, caption=cap, parse_mode=cap_pm,
            buttons=_buttons(reply_markup), force_document=True,
            attributes=[DocumentAttributeFilename(name)],
        )
        return SentMessage(self, m, chat_id)

    async def send_video(self, chat_id, video=None, caption=None,
                         parse_mode=None, reply_markup=None, **kw):
        # rich video: html body + <video src="tg://video?id=..."> in ONE message
        if is_rich(caption) and video and os.path.exists(str(video)):
            body = _premium(caption, "HTML")
            fh = open(str(video), "rb")
            try:
                res = await asyncio.to_thread(
                    send_rich, chat_id, body, reply_markup,
                    [{"id": "v1", "media": {"type": "video",
                                            "media": "attach://vfile"}}],
                    {"vfile": fh})
            finally:
                fh.close()
            if res:
                return SentMessage(self, _RichMsg(res.get("message_id")), chat_id)
            caption = to_plain(body)
            parse_mode = "HTML"
        m = await self.client.send_file(
            chat_id, video,
            caption=_premium(caption, parse_mode) if caption else None,
            parse_mode=_mode(caption, parse_mode),
            buttons=_buttons(reply_markup), supports_streaming=True,
        )
        return SentMessage(self, m, chat_id)

    async def get_chat(self, chat_id):
        ent = await self.client.get_entity(_peer(chat_id))
        return _ChatInfo(ent)

    async def get_chat_member(self, chat_id, user_id):
        from telethon.tl.functions.channels import GetParticipantRequest
        from telethon.tl.types import ChannelParticipantLeft
        try:
            res = await self.client(GetParticipantRequest(_peer(chat_id), user_id))
            if isinstance(res.participant, ChannelParticipantLeft):
                return _Member("left")
            return _Member("member")
        except Exception:
            return _Member("left")

    async def export_chat_invite_link(self, chat_id):
        from telethon.tl.functions.messages import ExportChatInviteRequest
        r = await self.client(ExportChatInviteRequest(_peer(chat_id)))
        return getattr(r, "link", None)

    async def delete_message(self, chat_id, message_id):
        await self.client.delete_messages(chat_id, message_id)


class FakeUser:
    def __init__(self, sender):
        self.id = sender.id
        self.username = getattr(sender, "username", None)
        name = " ".join(filter(None, [getattr(sender, "first_name", None),
                                      getattr(sender, "last_name", None)]))
        self.full_name = name or self.username or str(sender.id)


class FakeChat:
    def __init__(self, chat_id):
        self.id = chat_id


class FakeMessage:
    def __init__(self, bot, chat_id, text="", message_id=None):
        self._bot = bot
        self.chat_id = chat_id
        self.chat = FakeChat(chat_id)
        self.text = text
        self.message_id = message_id

    async def reply_text(self, text, parse_mode=None, reply_markup=None, **kw):
        return await self._bot.send_message(
            chat_id=self.chat_id, text=text, parse_mode=parse_mode,
            reply_markup=reply_markup,
        )


class FakeCallbackQuery:
    def __init__(self, event, bot, chat_id):
        self._event = event
        self._bot = bot
        self.data = event.data.decode() if isinstance(event.data, bytes) else str(event.data)
        self.message = type("M", (), {"message_id": getattr(event, "message_id", None)})()
        self.from_user = FakeUser(event.sender) if event.sender else None

    async def answer(self, *a, **kw):
        try:
            await self._event.answer()
        except Exception:
            pass

    async def edit_message_text(self, text, parse_mode=None, reply_markup=None, **kw):
        return await self._bot.edit_message_text(
            chat_id=self._event.chat_id, message_id=getattr(self._event, "message_id", None),
            text=text, parse_mode=parse_mode, reply_markup=reply_markup,
        )


class FakeUpdate:
    def __init__(self, event, bot, chat_id, callback_query=None):
        self.effective_user = FakeUser(event.sender) if getattr(event, "sender", None) else None
        self.effective_chat = FakeChat(chat_id)
        _mid = getattr(event, "id", None)
        if _mid is None:
            _mid = getattr(getattr(event, "message", None), "id", None)
        self.message = FakeMessage(bot, chat_id,
                                   getattr(event, "raw_text", "") or "", _mid)
        self.callback_query = callback_query


class FakeContext:
    def __init__(self, bot, args=None):
        self.bot = bot
        self.args = args or []


# ── handler map ────────────────────────────────────────────────────────
def sync_bot_commands():
    """Populate Telegram's left-side Menu button cleanly (admin commands hidden from regular users)."""
    user_cmds = [
        {"command": "start",   "description": "Open main menu"},
        {"command": "create",  "description": "Generate a temp email"},
        {"command": "inbox",   "description": "Check your inbox"},
        {"command": "list",    "description": "View your active mailboxes"},
        {"command": "domain",  "description": "Browse available domains"},
        {"command": "history", "description": "View saved messages"},
        {"command": "delete",  "description": "Delete a mailbox by ID"},
        {"command": "delall",  "description": "Delete all your mailboxes"},
        {"command": "stats",   "description": "View usage statistics"},
        {"command": "myinfo",  "description": "View your profile info"},
        {"command": "help",    "description": "Show help & command guide"},
    ]
    admin_cmds = user_cmds + [
        {"command": "admin",      "description": "Open Admin Panel"},
        {"command": "broadcast",  "description": "Broadcast message to users"},
        {"command": "ban",        "description": "Ban a user"},
        {"command": "unban",      "description": "Unban a user"},
        {"command": "addchannel", "description": "Add force-join channel"},
        {"command": "channels",   "description": "Manage force-join channels"},
        {"command": "logs",       "description": "View user logs"},
        {"command": "maintenance","description": "Toggle maintenance mode"},
        {"command": "dbinfo",     "description": "Database & backup status"},
        {"command": "exportjson", "description": "Export readable JSON backup"},
        {"command": "providercheck","description": "Check mail provider health"},
        {"command": "backup",     "description": "Backup database to GitHub"},
    ]
    try:
        requests.post(f"{API}/setMyCommands", json={"commands": user_cmds}, timeout=15)
        for aid in ADMIN_IDS:
            requests.post(
                f"{API}/setMyCommands",
                json={"commands": admin_cmds, "scope": {"type": "chat", "chat_id": aid}},
                timeout=15,
            )
    except Exception as e:
        print(f"setMyCommands warning: {e}")


COMMANDS = {
    "start":      start,
    "menu":       menu_cmd,
    "help":       help_cmd,
    "ping":       ping_cmd,
    "myinfo":     myinfo_cmd,
    "about":      about_cmd,
    "copyid":     copy_id_cmd,
    "inbox":      inbox_check_cmd,
    "admin":      admin_panel_cmd,
    "allow":      allow_user_cmd,
    "revoke":     revoke_user_cmd,
    "allowed":    allowed_cmd,
    "logs":       logs_cmd,
    "create":     create_email,
    "list":       list_emails,
    "allemails":  all_emails_cmd,
    "exportdb":   export_db_cmd,
    "importdb":   import_db_cmd,
    "backup":     backup_gh_cmd,
    "dbinfo":     db_info_cmd,
    "exportjson": export_json_cmd,
    "providercheck": providercheck_cmd,
    "maintenance":maintenance_cmd,
    "delete":     delete_email,
    "delall":     delete_all,
    "stats":      stats_cmd,
    "admins":     admins_cmd,
    "history":    history_cmd,
    "domain":     domain_cmd,
    "broadcast":  broadcast_cmd,
    "ban":        ban_cmd,
    "unban":      unban_cmd,
    "banned":     banned_cmd,
    "addchannel": addchannel_cmd,
    "channels":   channels_cmd,
}


async def main():
    global BOT_USERNAME
    init_db()
    # IMPORTANT: fill the module-level dict (handlers + monitor_email read this one).
    # The old code did `temp_emails = ...` here, which made a *local* copy, so after a
    # restart restored inboxes were invisible and their new mails were never saved.
    temp_emails.clear()
    temp_emails.update(db_load_active_emails())
    print(f"✅ Loaded {len(temp_emails)} active email(s).")
    print(f"✅ Admins: {ADMIN_IDS}")

    client = TelegramClient(
        SESSION, API_ID, API_HASH,
        connection=ConnectionTcpFull,
        timeout=20, connection_retries=5, retry_delay=2,
        auto_reconnect=True, use_ipv6=False,
    )
    # Only pin a datacenter if you explicitly ask for it (sandboxes that block 443).
    # Normal hosts like Render do not need this.
    dc_ip = os.getenv("TG_DC_IP")
    if dc_ip:
        client.session.set_dc(int(os.getenv("TG_DC") or "4"), dc_ip,
                              int(os.getenv("TG_DC_PORT") or "80"))
    bot = BotShim(client)

    await client.start(bot_token=BOT_TOKEN)
    me = await client.get_me()
    print(f"✅ MTProto connected as @{me.username} ({me.id})")
    if me.username and not os.getenv("BOT_USERNAME"):
        BOT_USERNAME = me.username      # deep-link buttons use the real username automatically
    await asyncio.to_thread(sync_bot_commands)

    # resume monitors for saved mailboxes
    for email_id, data in list(temp_emails.items()):
        print(f"▶ Resuming monitor for {data['email']}")
        asyncio.create_task(monitor_email(
            data["email"], data["token"], bot, data["created_by"],
            data.get("provider", "mailtm"), data.get("meta", {}),
        ))

    @client.on(events.NewMessage(incoming=True, pattern=r"^/\w+"))
    async def on_command(event):
        raw = (event.raw_text or "").strip()
        if not raw.startswith("/"):
            return
        parts = raw.split()
        name = parts[0][1:].split("@")[0].lower()
        fn = COMMANDS.get(name)
        if not fn:
            return
        if not is_admin(event.sender_id) and is_maintenance():
            await bot.send_message(
                event.chat_id, maintenance_notice_text(), parse_mode="HTML"
            )
            return
        ctx = FakeContext(bot, args=parts[1:])
        upd = FakeUpdate(event, bot, event.chat_id)
        try:
            await fn(upd, ctx)
        except Exception as e:
            print(f"handler /{name} error: {e}")
            await bot.send_message(event.chat_id, f"❌ Error: <code>{esc(e)}</code>",
                                   parse_mode="HTML")

    @client.on(events.NewMessage(incoming=True, func=lambda e: e.document is None and not (e.raw_text or "").startswith("/")))
    async def on_text(event):
        ctx = FakeContext(bot, args=[])
        upd = FakeUpdate(event, bot, event.chat_id)
        try:
            # keyboard button pressed? handle it first
            if await handle_keyboard_text(upd, ctx):
                return
            await text_input_handler(upd, ctx)
        except Exception as e:
            print(f"text handler error: {e}")

    @client.on(events.NewMessage(incoming=True))
    async def on_broadcast_msg(event):
        """Admin ka broadcast content — copyMessage se 100% waisa hi sabko.

        Strict guards (warna button dabane wala text khud broadcast ho jata tha):
          * sirf admin
          * PENDING == "broadcast" (abhi consume nahi hua)
          * message id prompt id se BADA ho (button press purana hota hai)
          * text koi keyboard label / command na ho
        """
        uid = event.sender_id
        if not is_admin(uid):
            return
        if PENDING.get(uid) != "broadcast":
            return
        prompt_mid = PENDING_BROADCAST.get(uid)
        mid = getattr(event, "id", None)
        if mid is None:
            mid = getattr(getattr(event, "message", None), "id", None)
        if prompt_mid and mid and mid <= prompt_mid:
            return  # ye wahi button-press message hai, content nahi
        raw = (event.raw_text or "").strip()
        if raw.startswith("/"):
            return
        if raw and _KEYBOARD_NORM.get(_norm_label(raw)):
            return  # keyboard button label, content nahi
        if event.document is not None and uid not in DB_IMPORT_PENDING:
            pass  # document broadcast allowed
        PENDING.pop(uid, None)
        PENDING_PROMPT.pop(uid, None)
        PENDING_BROADCAST.pop(uid, None)
        text = raw or None
        try:
            await _do_broadcast(bot, uid, text,
                                   src_chat=event.chat_id, src_mid=mid)
        except Exception as e:
            print(f"broadcast error: {e}")
            await bot.send_message(event.chat_id,
                                   f"\u274c Broadcast error: <code>{esc(e)}</code>",
                                   parse_mode="HTML")

    @client.on(events.NewMessage(incoming=True, func=lambda e: e.document is not None))
    async def on_document(event):
        """Admin ne .db file bheji -> import (restore) karo."""
        sender = event.sender_id
        if not is_admin(sender):
            return
        # sirf tab jab admin ne Import DB dabaya ho (warna normal document ignore)
        if sender not in DB_IMPORT_PENDING:
            return
        name = ""
        try:
            for a in event.document.attributes:
                if getattr(a, "file_name", None):
                    name = a.file_name
        except Exception:
            pass
        if name and not name.lower().endswith((".db", ".sqlite", ".sqlite3")):
            await bot.send_message(
                event.chat_id,
                "\u274c Sirf <code>.db</code> / <code>.sqlite</code> file bhejo.",
                parse_mode="HTML")
            return
        path = None
        try:
            path = await event.download_media(file="/tmp/db_import.db")
        except Exception as e:
            await bot.send_message(event.chat_id,
                                   f"\u274c Download fail: <code>{esc(e)}</code>",
                                   parse_mode="HTML")
            return
        if not path:
            return
        try:
            await db_restore(path, bot, event.chat_id)
        except Exception as e:
            print(f"db restore error: {e}")
            await bot.send_message(event.chat_id,
                                   f"\u274c Import error: <code>{esc(e)}</code>",
                                   parse_mode="HTML")
        finally:
            try:
                os.remove(path)
            except Exception:
                pass

    @client.on(events.CallbackQuery())
    async def on_button(event):
        cb = FakeCallbackQuery(event, bot, event.chat_id)
        upd = FakeUpdate(event, bot, event.chat_id, callback_query=cb)
        ctx = FakeContext(bot, args=[])
        try:
            await button_handler(upd, ctx)
        except Exception as e:
            print(f"button handler error: {e}")

    # ── graceful shutdown: Render sends SIGTERM on every deploy/restart ──
    import signal
    loop = asyncio.get_running_loop()
    stopping = {"on": False}

    async def _graceful():
        if stopping["on"]:
            return
        stopping["on"] = True
        print("🛑 Shutdown signal — pushing final backup to GitHub...")
        try:
            await asyncio.wait_for(asyncio.to_thread(hosting.backup_now, "shutdown"), 20)
        except Exception as e:
            print(f"final backup skipped: {e}")
        await client.disconnect()

    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, lambda: asyncio.ensure_future(_graceful()))
        except (NotImplementedError, RuntimeError):
            pass

    print("📡 MTProto polling started. Bot live.")
    await client.run_until_disconnected()


if __name__ == "__main__":
    hosting.configure(DB_PATH)          # 1) tell hosting.py where the DB is
    hosting.start_web_server()          # 2) bind $PORT immediately (Render needs it)
    hosting.restore_on_boot()           # 3) disk wiped? pull the DB back from GitHub
    hosting.start_background_workers()  # 4) GitHub auto-backup thread + keep-alive pinger
    while True:
        try:
            asyncio.run(main())
            break                       # clean exit (SIGTERM / Ctrl-C)
        except KeyboardInterrupt:
            print("🛑 stopped")
            break
        except Exception as e:
            print(f"❌ bot crashed: {e!r} — restarting in 15s", flush=True)
            time.sleep(15)
