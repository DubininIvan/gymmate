import gzip
import hashlib
import json
import mimetypes
import os
import re
import secrets
import shutil
import smtplib
import sqlite3
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import OrderedDict
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage

from flask import Flask, jsonify, redirect, request, send_from_directory

mimetypes.add_type("image/webp", ".webp")

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
STATIC_DIR = os.path.join(BASE_DIR, "static")


def _resolve_data_dir():
    env_dir = (os.environ.get("DATA_DIR") or "").strip()
    candidates = [env_dir] if env_dir else ["/var/data", os.path.join(BASE_DIR, "data")]
    for path in candidates:
        try:
            if os.path.isdir(path) and os.access(path, os.W_OK):
                return path
        except Exception:
            pass
    return BASE_DIR


DATA_DIR = _resolve_data_dir()
DB_PATH = os.path.join(DATA_DIR, "orders.db")
if DATA_DIR != BASE_DIR:
    _old_db = os.path.join(BASE_DIR, "orders.db")
    if not os.path.exists(DB_PATH) and os.path.exists(_old_db):
        try:
            shutil.copy2(_old_db, DB_PATH)
        except Exception:
            pass

# Внешняя облачная база (например, бесплатный Neon / Supabase Postgres).
# Если задана переменная окружения DATABASE_URL — работаем с ней, иначе SQLite.
DATABASE_URL = (os.environ.get("DATABASE_URL") or "").strip()
if DATABASE_URL.startswith("postgres://"):
    DATABASE_URL = "postgresql://" + DATABASE_URL[len("postgres://"):]
USE_PG = bool(DATABASE_URL)


class _DB:
    """Небольшая обёртка над SQLite/Postgres с единым интерфейсом execute()."""

    def __init__(self):
        self.is_pg = USE_PG
        if USE_PG:
            import psycopg2
            import psycopg2.extras
            self._extras = psycopg2.extras
            self._conn = psycopg2.connect(DATABASE_URL)
        else:
            self._conn = sqlite3.connect(DB_PATH)
            self._conn.row_factory = sqlite3.Row

    def execute(self, sql, params=()):
        if self.is_pg:
            cur = self._conn.cursor(cursor_factory=self._extras.RealDictCursor)
            cur.execute(sql.replace("?", "%s"), tuple(params))
            return cur
        return self._conn.execute(sql, tuple(params))

    def insert_id(self, sql, params=()):
        if self.is_pg:
            cur = self.execute(sql + " RETURNING id", params)
            row = cur.fetchone()
            return row["id"] if row else None
        cur = self._conn.execute(sql, tuple(params))
        return cur.lastrowid

    def commit(self):
        self._conn.commit()

    def close(self):
        try:
            self._conn.close()
        except Exception:
            pass

ORIGIN = "https://salestracker.tg"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/126 Safari/537.36")

# Наценки/комиссии, % от цены лота на бирже
SHOP_FEE_PCT = 6.0      # комиссия магазина (наш заработок), итоговая наценка 12% с трейдером и выводом
TRADER_FEE_PCT = 5.0    # комиссия трейдера
WITHDRAW_FEE_PCT = 1.0  # комиссия за вывод с биржи
FIXED_FEE_TON = 1.2     # стандартная фиксированная надбавка к каждому лоту, TON
REFRESH_SEC = 5

# Реквизиты для оплаты (выдаются по очереди при создании заявки)
SBP_PHONE = "+7 928 842 4272"
SBP_BANK = "Т-Банк"
SBP_RECIPIENT = "Максим.М."
SBP_PHONE_2 = "+7 918 357 0006"
SBP_BANK_2 = "Озон"
TON_WALLET = "UQB1MdYPbFEvZhB5Ib2-qPgYr7mCOhhQiUv_q6_4pxJICYdh"
TON_WALLET_2 = "UQAtQhQjiKQYxXxPshe2XX3vy-jgcdrZMp6gOZHjauxa1Ykc"

# Список реквизитов для ротации. type: "sbp" или "crypto".
# SBP: phone, bank, recipient (необязательно); crypto: network/symbol, address.
# На каждый банк — отдельная запись с номером телефона.
PAYMENT_REQUISITES = [
    {"id": "sbp-1", "type": "sbp", "method": "СБП", "phone": SBP_PHONE,
     "bank": "Т-Банк", "recipient": SBP_RECIPIENT},
    {"id": "sbp-2", "type": "sbp", "method": "СБП", "phone": SBP_PHONE,
     "bank": "ВТБ", "recipient": SBP_RECIPIENT},
    {"id": "sbp-3", "type": "sbp", "method": "СБП", "phone": SBP_PHONE_2,
     "bank": "Озон"},
    {"id": "sbp-4", "type": "sbp", "method": "СБП", "phone": SBP_PHONE_2,
     "bank": "ВТБ"},
    {"id": "ton-1", "type": "crypto", "method": "TON", "network": "TON",
     "symbol": "TON", "address": TON_WALLET},
    {"id": "ton-2", "type": "crypto", "method": "TON", "network": "TON",
     "symbol": "TON", "address": TON_WALLET_2},
]

# Статусы заказа
STATUS_NEW = "ожидает оплаты"
STATUS_PAID = "оплата подтверждена"
STATUS_WORK = "в работе"
STATUS_DONE = "выполнена"
STATUS_REJECT = "отклонена"
ACTIVE_STATUSES = (STATUS_NEW, STATUS_PAID, STATUS_WORK)
DEFAULT_WORKER_SHARE = 30.0
ADMIN_SESSION_HOURS = 12
ADMIN_SESSION_SECONDS = ADMIN_SESSION_HOURS * 3600
ADMIN_2FA_TTL = 300
ADMIN_2FA_MAX_ATTEMPTS = 5
WORKER_TOKEN_DAYS = 180
ADMIN_PBKDF2_ITERS = 260000
LOGIN_FAIL_LIMIT = 8
LOGIN_FAIL_WINDOW = 600
WORKER_LOGIN_FAIL_LIMIT = 15
PAYMENT_MINUTES = 30
PAYMENTS_UNAVAILABLE = True
MSK = timezone(timedelta(hours=3))


def _env_int(name, default):
    try:
        return int(os.environ.get(name) or default)
    except (TypeError, ValueError):
        return default


# Уведомления (настраиваются переменными окружения на Render)
SMTP_HOST = (os.environ.get("SMTP_HOST") or "").strip()
SMTP_PORT = _env_int("SMTP_PORT", 465)
SMTP_USER = (os.environ.get("SMTP_USER") or "").strip()
SMTP_PASS = os.environ.get("SMTP_PASS") or ""
SMTP_FROM = (os.environ.get("SMTP_FROM") or SMTP_USER).strip()
RESEND_API_KEY = (os.environ.get("RESEND_API_KEY") or "").strip()
EMAIL_FROM = (os.environ.get("EMAIL_FROM") or SMTP_FROM or "onboarding@resend.dev").strip()
ORDER_EMAIL_TO = (os.environ.get("ORDER_EMAIL_TO") or SMTP_USER).strip()
TELEGRAM_BOT_TOKEN = (os.environ.get("TELEGRAM_BOT_TOKEN") or "").strip()
TELEGRAM_ADMIN_CHAT_ID = (os.environ.get("TELEGRAM_ADMIN_CHAT_ID") or os.environ.get("TELEGRAM_CHAT_ID") or "").strip()
TELEGRAM_ADMIN_CHAT_IDS = (os.environ.get("TELEGRAM_ADMIN_CHAT_IDS") or "").strip()
BOT_API_SECRET = (os.environ.get("BOT_API_SECRET") or "").strip()
PLATEGA_MERCHANT_ID = (os.environ.get("PLATEGA_MERCHANT_ID") or "").strip()
PLATEGA_SECRET = (os.environ.get("PLATEGA_SECRET") or "").strip()
PLATEGA_API_URL = (os.environ.get("PLATEGA_API_URL") or "https://api.payplatform.cc").strip().rstrip("/")
PUBLIC_BASE_URL = (os.environ.get("PUBLIC_BASE_URL") or "https://vanormous.onrender.com").strip().rstrip("/")
PLATEGA_METHODS = {
    2: "СБП (QR-код)",
    13: "Криптовалюта (TON/USDT)",
}
DEFAULT_TELEGRAM_ADMIN_CHAT_IDS = ("8465608113", "8704905776")
ADMIN_PANEL_SLUG = re.sub(
    r"[^a-zA-Z0-9_-]", "",
    (os.environ.get("ADMIN_PATH") or "vn-panel-4f7c9a").strip().strip("/"),
) or "vn-panel-4f7c9a"
COOKIE_SECURE = (os.environ.get("COOKIE_SECURE") or "1").strip().lower() not in ("0", "false", "no")

# Бот заявок на изменения (отдельный Telegram-бот: друг присылает заявки, Иван получает уведомления)
REQUESTS_BOT_TOKEN = (os.environ.get("REQUESTS_BOT_TOKEN") or "").strip()
REQUESTS_BOT_ADMIN_CHAT_ID = (
    os.environ.get("REQUESTS_BOT_ADMIN_CHAT_ID")
    or os.environ.get("TELEGRAM_ADMIN_CHAT_ID")
    or ""
).strip()
if REQUESTS_BOT_ADMIN_CHAT_ID and not re.match(r"^-?\d{5,20}$", REQUESTS_BOT_ADMIN_CHAT_ID):
    REQUESTS_BOT_ADMIN_CHAT_ID = ""

# Бот проверки PDF-чеков (aiogram, long polling в фоновом потоке этого же сервиса).
# Переменные окружения: RECEIPT_BOT_TOKEN (обязательно для запуска),
# RECEIPT_BOT_ALLOWED_USER_IDS (необязательно, белый список Telegram-ID),
# RECEIPT_BOT_VERIFY_QR (необязательно, 1/0 — GET по ссылке из QR).
RECEIPT_BOT_TOKEN = (os.environ.get("RECEIPT_BOT_TOKEN") or "").strip()
RECEIPT_BOT_ALLOWED_USER_IDS = (os.environ.get("RECEIPT_BOT_ALLOWED_USER_IDS") or "").strip()
RECEIPT_BOT_VERIFY_QR = (os.environ.get("RECEIPT_BOT_VERIFY_QR") or "1").strip()
_receipt_bot_state = {
    "configured": bool(RECEIPT_BOT_TOKEN), "running": False, "stage": "",
    "username": "", "bot_id": None, "last_error": "", "started_at": 0.0,
}

# Бот новых лотов MRKT (многопользовательский, long polling в фоновом потоке).
# Переменные окружения: MARKET_BOT_TOKEN (обязательно для запуска),
# MARKET_BOT_CHANNEL (необязательно, канал для обязательной подписки,
# по умолчанию VanormousProduction).
MARKET_BOT_TOKEN = (os.environ.get("MARKET_BOT_TOKEN") or "").strip()
MARKET_BOT_CHANNEL = ((os.environ.get("MARKET_BOT_CHANNEL") or "VanormousProduction").strip().lstrip("@")
                      or "VanormousProduction")
_market_bot_state = {
    "configured": bool(MARKET_BOT_TOKEN), "running": False, "stage": "",
    "username": "", "last_error": "", "started_at": 0.0, "last_ok_at": 0.0,
    "users_count": 0, "baseline_at": 0.0, "last_new_at": 0.0,
    "telegram_error": "", "market_error": "", "last_market_ok_at": 0.0,
    "last_mrkt_count": 0, "last_new_count": 0, "last_notified": 0,
}

app = Flask(__name__, static_folder=None)
app.config["SEND_FILE_MAX_AGE_DEFAULT"] = 604800

_state = {"ton_usd": 0.7078, "usd_rub": 83.36, "rates_ts": 0.0}
_lock = threading.Lock()
_token = {"value": None, "expires": 0.0}
_tok_lock = threading.Lock()
_cache = {}
_cache_lock = threading.Lock()


def _headers(token=None):
    h = {
        "User-Agent": UA,
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "ru,en;q=0.9",
        "Origin": ORIGIN,
        "Referer": ORIGIN + "/market",
    }
    if token:
        h["X-St-Token"] = token
    return h


def _get_token(force=False):
    with _tok_lock:
        if not force and _token["value"] and _token["expires"] - time.time() > 30:
            return _token["value"]
        req = urllib.request.Request(ORIGIN + "/v1/session", headers=_headers())
        with urllib.request.urlopen(req, timeout=20) as r:
            j = json.loads(r.read().decode("utf-8", "replace"))
        _token["value"] = j.get("token")
        _token["expires"] = float(j.get("expires") or 0)
        return _token["value"]


def api_get(path, params=None, retry=True):
    url = ORIGIN + path
    if params:
        q = {k: v for k, v in params.items() if v not in (None, "")}
        if q:
            url += "?" + urllib.parse.urlencode(q)
    req = urllib.request.Request(url, headers=_headers(_get_token()))
    try:
        with urllib.request.urlopen(req, timeout=25) as r:
            return json.loads(r.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as e:
        if e.code == 401 and retry:
            _get_token(force=True)
            return api_get(path, params, retry=False)
        raise


def cached(key, ttl, fn):
    now = time.time()
    with _cache_lock:
        c = _cache.get(key)
        if c and now - c[0] < ttl:
            return c[1]
    val = fn()
    with _cache_lock:
        _cache[key] = (now, val)
    return val


_lottie_map = None
_lottie_lock = threading.Lock()
_lottie_raw_cache = {}
_lottie_raw_lock = threading.Lock()
_lot_anim_cache = OrderedDict()
_lot_anim_lock = threading.Lock()
_LOT_ANIM_CACHE_MAX = 80


def lottie_source(slug):
    global _lottie_map
    if _lottie_map is None:
        with _lottie_lock:
            if _lottie_map is None:
                try:
                    with open(os.path.join(STATIC_DIR, "lottie-map.json"), encoding="utf-8") as f:
                        _lottie_map = json.load(f)
                except Exception:
                    _lottie_map = {}
    return _lottie_map.get(str(slug or "").lower()) or ""


def lottie_for(slug):
    safe_slug = re.sub(r"[^a-z0-9\-]", "", str(slug or "").lower())
    url = lottie_source(safe_slug)
    if not url:
        return ""
    if urllib.parse.urlparse(url).netloc == "cdn.changes.tg":
        return url
    return "/api/lottie/" + safe_slug


def refresh_rates():
    try:
        req = urllib.request.Request("https://www.cbr-xml-daily.ru/daily_json.js",
                                     headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=20) as r:
            j = json.loads(r.read().decode("utf-8", "replace"))
        val = float(j["Valute"]["USD"]["Value"])
        with _lock:
            _state["usd_rub"] = val
    except Exception:
        pass
    try:
        req = urllib.request.Request(
            "https://api.coingecko.com/api/v3/simple/price?ids=the-open-network&vs_currencies=usd",
            headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=20) as r:
            j = json.loads(r.read().decode("utf-8", "replace"))
        v = (j.get("the-open-network") or {}).get("usd")
        if v:
            with _lock:
                _state["ton_usd"] = float(v)
    except Exception:
        pass
    with _lock:
        _state["rates_ts"] = time.time()


def rates():
    with _lock:
        ts = _state["rates_ts"]
    if time.time() - ts > 120:
        refresh_rates()
    with _lock:
        return {"ton_usd": round(_state["ton_usd"], 4), "usd_rub": round(_state["usd_rub"], 2)}


def fees(price_ton):
    base = float(price_ton or 0)
    trader = base * TRADER_FEE_PCT / 100.0
    withdraw = base * WITHDRAW_FEE_PCT / 100.0
    shop = base * SHOP_FEE_PCT / 100.0
    fixed = FIXED_FEE_TON if base > 0 else 0.0
    total = base + trader + withdraw + shop + fixed
    r = rates()
    return {
        "base_ton": round(base, 2),
        "trader_fee_ton": round(trader, 2),
        "withdraw_fee_ton": round(withdraw, 2),
        "shop_fee_ton": round(shop, 2),
        "fixed_fee_ton": round(fixed, 2),
        "total_ton": round(total, 2),
        "total_usd": round(total * r["ton_usd"], 2),
        "total_rub": round(total * r["ton_usd"] * r["usd_rub"], 0),
    }


def _f(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


VENUE_LABELS = {
    "mrkt": "MRKT",
    "portals": "Portals",
    "getgems": "Getgems",
    "fragment": "Fragment",
    "tonnel": "Tonnel",
    "marketapp": "Market App",
    "gates": "Gates",
    "telegram": "Telegram Market",
    "telegrammart": "Telegram Market",
    "telegrammarket": "Telegram Market",
    "telegramownmarket": "Telegram Market",
}


def _venue_label(value):
    raw = str(value or "").strip()
    if not raw:
        return ""
    key = re.sub(r"[^a-z0-9]", "", raw.lower())
    return VENUE_LABELS.get(key, raw[:60])


def decorate_lot(it):
    listing = it.get("listing") or {}
    price = _f(listing.get("price"))
    md = it.get("model") or {}
    bd = it.get("backdrop") or {}
    sy = it.get("symbol") or {}
    venue = _venue_label(listing.get("venue") or listing.get("market") or listing.get("marketplace") or
                         it.get("venue") or it.get("market") or it.get("marketplace"))
    return {
        "id": f"{it.get('gift_slug')}-{it.get('serial')}",
        "slug": it.get("gift_slug"),
        "platform": venue,
        "lottie": lottie_for(it.get("gift_slug")),
        "gift_name": it.get("gift_name"),
        "serial": it.get("serial"),
        "title": it.get("title"),
        "model": {"name": md.get("name"), "rarity": md.get("rarity_percent")},
        "backdrop": {"name": bd.get("name"), "rarity": bd.get("rarity_percent")},
        "symbol": {"name": sy.get("name"), "rarity": sy.get("rarity_percent")},
        "thumb": it.get("thumb_url") or it.get("art_url") or it.get("image_url"),
        "art": it.get("art_url") or it.get("image_url"),
        "image": it.get("image_url") or it.get("art_url"),
        "colors": it.get("colors") or {},
        "listing_price_ton": round(price, 2),
        "last_sale": it.get("last_sale"),
        "listed_at": listing.get("listed_at"),
        "updated_at": it.get("updated_at"),
        "price": fees(price) if price else None,
        "fees_cfg": {"shop": SHOP_FEE_PCT, "trader": TRADER_FEE_PCT, "withdraw": WITHDRAW_FEE_PCT, "fixed_ton": FIXED_FEE_TON},
    }


def fetch_all_collections():
    out, cursor = [], None
    for _ in range(5):
        params = {"limit": 100}
        if cursor:
            params["cursor"] = cursor
        j = api_get("/v1/collections", params)
        out.extend(j.get("items") or [])
        cursor = j.get("next_cursor")
        if not cursor:
            break
    return out


def decorate_collection(c):
    floor = _f(c.get("floor_price")) or _f(c.get("last_sale_price"))
    chg = c.get("change")
    slug = c.get("slug")
    still = c.get("still_url")
    thumb = still
    safe_slug = re.sub(r"[^a-z0-9\-]", "", str(slug or "").lower())
    if safe_slug and os.path.isfile(os.path.join(STATIC_DIR, "thumbs", safe_slug + ".webp")):
        thumb = "/static/thumbs/" + safe_slug + ".webp"
    return {
        "slug": slug,
        "name": c.get("name"),
        "image": still,
        "thumb": thumb,
        "lottie": lottie_for(slug),
        "floor_ton": round(floor, 2),
        "last_sale_ton": round(_f(c.get("last_sale_price")), 2),
        "change": _f(chg) if chg not in (None, "") else None,
        "volume_24h": round(_f(c.get("volume_24h")), 2),
        "sales_count": c.get("sales_count"),
        "upgraded_count": c.get("upgraded_count"),
        "fees": fees(floor) if floor else None,
    }


@app.get("/ping")
def ping():
    # Лёгкий keep-alive для внешнего cron-пинга: без БД и внешних запросов.
    return jsonify({"ok": True})


@app.get("/")
def index():
    return send_from_directory(STATIC_DIR, "index.html")


@app.get("/" + ADMIN_PANEL_SLUG)
@app.get("/" + ADMIN_PANEL_SLUG + "/")
def admin_page():
    resp = send_from_directory(STATIC_DIR, "admin.html")
    resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, private"
    resp.headers["Pragma"] = "no-cache"
    resp.headers["X-Robots-Tag"] = "noindex, nofollow, noarchive"
    return resp


@app.get("/token")
@app.get("/token/")
def token_page():
    return send_from_directory(STATIC_DIR, "token.html")


@app.get("/token/<worker_token>")
def token_page_with_token(worker_token):
    return redirect("/token", code=302)


@app.get("/terms")
def terms_page():
    return send_from_directory(STATIC_DIR, "terms.html")


@app.get("/privacy")
def privacy_page():
    return send_from_directory(STATIC_DIR, "privacy.html")


@app.get("/tariffs")
def tariffs_page():
    return send_from_directory(STATIC_DIR, "tariffs.html")


@app.get("/unavailable")
def unavailable_page():
    # Старые закэшированные страницы могут вести сюда при нажатии «Оплатить».
    # Возвращаем пользователя на свежую главную в обход старого кэша.
    resp = redirect("/?fresh=1", code=302)
    resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, private"
    resp.headers["Pragma"] = "no-cache"
    resp.headers["Expires"] = "0"
    return resp


@app.get("/payment-result")
def payment_result_page():
    return send_from_directory(STATIC_DIR, "payment-result.html")


@app.before_request
def _force_https():
    if (request.headers.get("X-Forwarded-Proto") or "").lower() == "http":
        return redirect(request.url.replace("http://", "https://", 1), code=301)
    return None


@app.after_request
def _security_headers(resp):
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    path = (request.path or "").rstrip("/")
    sensitive = (
        path.startswith("/api/admin")
        or path == "/token"
        or path.startswith("/token/")
        or path == "/" + ADMIN_PANEL_SLUG
    )
    # Мини-приложение Telegram на части платформ открывает сайт в iframe,
    # поэтому для обычных страниц разрешаем рамку только доменам Telegram.
    if sensitive:
        resp.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
        frame_ancestors = "'self'"
    else:
        resp.headers.pop("X-Frame-Options", None)
        frame_ancestors = (
            "'self' https://web.telegram.org https://telegram.org "
            "https://*.telegram.org https://t.me https://*.t.me"
        )
    resp.headers.setdefault(
        "Content-Security-Policy",
        "default-src 'self'; script-src 'self' 'unsafe-inline' https://telegram.org; style-src 'self' 'unsafe-inline'; "
        "img-src 'self' data: blob: https:; font-src 'self' data:; connect-src 'self' https:; "
        "media-src 'self' https: blob:; frame-ancestors " + frame_ancestors + "; "
        "base-uri 'self'; form-action 'self'",
    )
    resp.headers.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
    if request.is_secure or (request.headers.get("X-Forwarded-Proto") or "").lower() == "https":
        resp.headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
    if sensitive or resp.mimetype == "text/html":
        # HTML-страницы не кэшируем, иначе пользователи и Telegram WebView
        # остаются на старой версии сайта с неработающей оплатой.
        resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, private"
        resp.headers["Pragma"] = "no-cache"
        resp.headers["Expires"] = "0"
    if sensitive:
        resp.headers["X-Robots-Tag"] = "noindex, nofollow, noarchive"
    # Сжимаем текстовые ответы и JSON: HTML сайта и JS Lottie весят заметно меньше.
    compressible = {
        "text/html", "text/css", "text/plain", "text/javascript",
        "application/javascript", "application/json", "application/xml",
        "image/svg+xml",
    }
    if (request.method in ("GET", "HEAD") and resp.status_code == 200
            and "gzip" in (request.headers.get("Accept-Encoding") or "").lower()
            and not resp.headers.get("Content-Encoding")
            and resp.mimetype in compressible):
        resp.direct_passthrough = False
        raw = resp.get_data()
        if len(raw) > 800:
            resp.set_data(gzip.compress(raw, compresslevel=6))
            resp.headers["Content-Encoding"] = "gzip"
            resp.headers["Content-Length"] = str(len(resp.get_data()))
            vary = resp.headers.get("Vary")
            resp.headers["Vary"] = (vary + ", Accept-Encoding") if vary else "Accept-Encoding"
    return resp


@app.get("/static/<path:path>")
def static_files(path):
    if path.replace("\\", "/").lower() == "admin.html":
        return jsonify({"ok": False, "error": "not found"}), 404
    low = path.replace("\\", "/").lower()
    if low.startswith("thumbs/") or low.endswith((".png", ".jpg", ".jpeg", ".webp", ".svg", ".ico")):
        max_age = 7 * 24 * 3600
    elif low.endswith((".js", ".css", ".json")):
        max_age = 24 * 3600
    else:
        max_age = 3600
    resp = send_from_directory(STATIC_DIR, path, max_age=max_age, conditional=True)
    return resp


@app.get("/api/catalog")
def api_catalog():
    try:
        items = cached("collections", 4, fetch_all_collections)
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 502
    data = [decorate_collection(c) for c in items]
    for i, d in enumerate(data):
        d["rank"] = i + 1
    return jsonify({
        "ok": True,
        "count": len(data),
        "items": data,
        "rates": rates(),
        "fees_cfg": {"shop": SHOP_FEE_PCT, "trader": TRADER_FEE_PCT, "withdraw": WITHDRAW_FEE_PCT, "fixed_ton": FIXED_FEE_TON},
        "refresh_sec": REFRESH_SEC,
        "updated_text": _msk_now().strftime("%H:%M:%S"),
    })


@app.get("/api/collection/<slug>")
def api_collection(slug):
    slug = re.sub(r"[^a-z0-9\-]", "", slug.lower())[:80]
    if not slug:
        return jsonify({"ok": False, "error": "bad slug"}), 400
    try:
        info = cached("coll:" + slug, 4, lambda: api_get(f"/v1/collections/{slug}"))
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 502
    floors = {}
    try:
        fl = cached("floors:" + slug, 10, lambda: api_get(f"/v1/collections/{slug}/floors"))
        for m in fl.get("models") or []:
            floors[m.get("name")] = m
    except Exception:
        pass
    models = []
    for m in info.get("models") or []:
        name = m.get("name")
        flm = floors.get(name) or {}
        floor = _f(flm.get("price"))
        rpm = m.get("rarity_per_mille")
        models.append({
            "name": name,
            "slug": m.get("slug"),
            "rarity_pct": round(rpm / 10.0, 1) if rpm is not None else None,
            "floor_ton": round(floor, 2),
            "fees": fees(floor) if floor else None,
            "last_sale_ton": round(_f(m.get("last_sale_price")), 2),
        })
    models.sort(key=lambda x: (x["floor_ton"] or 999999, x["name"] or ""))
    still = info.get("still_url")
    thumb = still
    if os.path.isfile(os.path.join(STATIC_DIR, "thumbs", slug + ".webp")):
        thumb = "/static/thumbs/" + slug + ".webp"
    return jsonify({
        "ok": True,
        "slug": info.get("slug") or slug,
        "name": info.get("name"),
        "image": still,
        "thumb": thumb,
        "lottie": lottie_for(slug) or info.get("lottie_url") or "",
        "last_sale_ton": round(_f(info.get("last_sale_price")), 2),
        "volume_24h": round(_f(info.get("volume_24h")), 2),
        "sales_count": info.get("sales_count"),
        "average_ton": round(_f(info.get("average")), 2),
        "highest_ton": round(_f(info.get("highest")), 2),
        "models": models,
        "rates": rates(),
        "updated_text": _msk_now().strftime("%H:%M:%S"),
    })


@app.get("/api/lottie/<slug>")
def api_lottie(slug):
    slug = re.sub(r"[^a-z0-9\-]", "", slug.lower())[:80]
    url = lottie_source(slug)
    if not url:
        return jsonify({"ok": False, "error": "not found"}), 404
    with _lottie_raw_lock:
        raw = _lottie_raw_cache.get(url)
    if raw is None:
        try:
            req = urllib.request.Request(url, headers={
                "User-Agent": UA,
                "Accept": "application/json, */*",
                "Referer": ORIGIN + "/market",
            })
            with urllib.request.urlopen(req, timeout=20) as r:
                raw = r.read(3_000_000)
            json.loads(raw.decode("utf-8", "replace"))
            with _lottie_raw_lock:
                _lottie_raw_cache[url] = raw
        except Exception as exc:
            return jsonify({"ok": False, "error": str(exc)}), 502
    return app.response_class(raw, mimetype="application/json", headers={
        "Cache-Control": "public, max-age=86400",
    })


@app.get("/api/lot-animation/<slug>/<serial>")
def api_lot_animation(slug, serial):
    slug = re.sub(r"[^a-z0-9\-]", "", slug.lower())[:80]
    serial = re.sub(r"[^0-9]", "", str(serial))[:20]
    if not slug or not serial:
        return jsonify({"ok": False, "error": "bad lot"}), 400
    key = slug + "-" + serial
    with _lot_anim_lock:
        raw = _lot_anim_cache.get(key)
        if raw is not None:
            _lot_anim_cache.move_to_end(key)
            return app.response_class(raw, mimetype="application/json", headers={
                "Cache-Control": "public, max-age=86400",
            })
    hdr = {
        "User-Agent": UA,
        "Accept": "application/x-tgsticker, application/json, */*",
        "Referer": "https://fragment.com/",
    }
    try:
        req = urllib.request.Request("https://nft.fragment.com/gift/" + key + ".tgs", headers=hdr)
        with urllib.request.urlopen(req, timeout=15) as r:
            gz = r.read(2_000_000)
        raw = gzip.decompress(gz)
        json.loads(raw.decode("utf-8", "replace"))
    except Exception:
        try:
            req = urllib.request.Request("https://nft.fragment.com/gift/" + key + ".lottie.json", headers=hdr)
            with urllib.request.urlopen(req, timeout=15) as r:
                raw = r.read(3_000_000)
            json.loads(raw.decode("utf-8", "replace"))
        except Exception as exc:
            return jsonify({"ok": False, "error": str(exc)}), 502
    with _lot_anim_lock:
        _lot_anim_cache[key] = raw
        while len(_lot_anim_cache) > _LOT_ANIM_CACHE_MAX:
            _lot_anim_cache.popitem(last=False)
    return app.response_class(raw, mimetype="application/json", headers={
        "Cache-Control": "public, max-age=86400",
    })


@app.get("/api/lots/<slug>")
def api_lots(slug):
    slug = re.sub(r"[^a-z0-9\-]", "", slug.lower())[:80]
    if not slug:
        return jsonify({"ok": False, "error": "bad slug"}), 400
    model = (request.args.get("model") or "").strip()
    backdrop = (request.args.get("backdrop") or "").strip()
    symbol = (request.args.get("symbol") or "").strip()
    sort = (request.args.get("sort") or "listing").strip()
    if sort not in ("listing", "price", "rarity", "serial", "recent"):
        sort = "listing"
    cursor = (request.args.get("cursor") or "").strip()
    try:
        limit = int(request.args.get("limit") or 24)
    except ValueError:
        limit = 24
    limit = max(1, min(50, limit))

    params = {"collection": slug, "for_sale": "true", "sort": sort, "limit": limit}
    if model:
        params["model"] = model
    if backdrop:
        params["backdrop"] = backdrop
    if symbol:
        params["symbol"] = symbol
    if cursor:
        params["cursor"] = cursor
    key = f"lots:{slug}:{model}:{backdrop}:{symbol}:{sort}:{cursor}:{limit}"
    try:
        j = cached(key, 4, lambda: api_get("/v1/nfts", params))
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 502
    items = [decorate_lot(it) for it in (j.get("items") or [])]
    return jsonify({
        "ok": True,
        "slug": slug,
        "model": model,
        "backdrop": backdrop,
        "symbol": symbol,
        "items": items,
        "next_cursor": j.get("next_cursor"),
        "rates": rates(),
        "updated_text": _msk_now().strftime("%H:%M:%S"),
    })


@app.get("/api/lookup")
def api_lookup():
    q = (request.args.get("q") or "").strip()
    collection = (request.args.get("collection") or "").strip().lower()
    if not q:
        return jsonify({"ok": False, "error": "empty q"}), 400
    params = {"q": q}
    if collection:
        params["collection"] = re.sub(r"[^a-z0-9\-]", "", collection)
    try:
        j = api_get("/v1/nfts/lookup", params)
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 502
    return jsonify({"ok": True, "items": [decorate_lot(it) for it in (j.get("items") or [])]})


@app.get("/api/search")
def api_search():
    q = (request.args.get("q") or "").strip()[:120]
    gift = re.sub(r"[^a-z0-9\-]", "", (request.args.get("gift") or "").strip().lower())[:80]
    model = (request.args.get("model") or "").strip()[:80]
    backdrop = (request.args.get("backdrop") or "").strip()[:80]
    symbol = (request.args.get("symbol") or "").strip()[:80]
    serial = (request.args.get("serial") or "").strip()[:30]
    sort = (request.args.get("sort") or "price").strip()
    if sort not in ("listing", "price", "rarity", "serial", "recent"):
        sort = "listing"
    cursor = (request.args.get("cursor") or "").strip()
    try:
        limit = max(1, min(50, int(request.args.get("limit") or 24)))
    except (TypeError, ValueError):
        limit = 24
    serial_q = serial.lstrip("#").strip()
    if not serial_q and q:
        m = re.search(r"(?:#|nft/)?(\d{1,12})\b", q)
        if m:
            serial_q = m.group(1)
    if not gift and q:
        try:
            colls = cached("collections", 4, fetch_all_collections)
        except Exception:
            colls = []
        qlow = q.lower().strip()
        best = None
        for c in colls:
            if qlow in (str(c.get("name") or "").lower(), str(c.get("slug") or "").lower()):
                best = c
                break
        if best is None and qlow:
            for c in colls:
                cn = str(c.get("name") or "").lower()
                cs = str(c.get("slug") or "").lower()
                if qlow in cn or qlow in cs or (cn and cn in qlow):
                    best = c
                    break
        if best:
            gift = re.sub(r"[^a-z0-9\-]", "", str(best.get("slug") or "").lower())
    try:
        if serial_q:
            params = {"q": serial_q}
            if gift:
                params["collection"] = gift
            j = api_get("/v1/nfts/lookup", params)
            raw = j.get("items") or []
            next_cursor = None
            kind = "serial"
        elif gift:
            params = {"collection": gift, "for_sale": "true", "sort": sort, "limit": limit}
            if model:
                params["model"] = model
            if backdrop:
                params["backdrop"] = backdrop
            if symbol:
                params["symbol"] = symbol
            if cursor:
                params["cursor"] = cursor
            key = f"search:{gift}:{model}:{backdrop}:{symbol}:{sort}:{cursor}:{limit}"
            j = cached(key, 4, lambda: api_get("/v1/nfts", params))
            raw = j.get("items") or []
            next_cursor = j.get("next_cursor")
            kind = "gift"
        else:
            return jsonify({"ok": True, "items": [], "next_cursor": None, "gift": "", "kind": "none",
                            "message": "Выберите подарок или укажите номер лота", "rates": rates(),
                            "updated_text": _msk_now().strftime("%H:%M:%S")})
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 502
    items = [decorate_lot(it) for it in raw]
    if model:
        mq = model.lower()
        items = [x for x in items if mq in str((x.get("model") or {}).get("name") or "").lower()]
    if backdrop:
        bq = backdrop.lower()
        items = [x for x in items if bq in str((x.get("backdrop") or {}).get("name") or "").lower()]
    if symbol:
        sq = symbol.lower()
        items = [x for x in items if sq in str((x.get("symbol") or {}).get("name") or "").lower()]
    return jsonify({"ok": True, "items": items, "next_cursor": next_cursor, "gift": gift, "kind": kind,
                    "rates": rates(), "updated_text": _msk_now().strftime("%H:%M:%S")})


@app.get("/api/collection-options/<slug>")
def api_collection_options(slug):
    slug = re.sub(r"[^a-z0-9\-]", "", slug.lower())[:80]
    if not slug:
        return jsonify({"ok": False, "error": "bad slug"}), 400
    try:
        info = cached("coll:" + slug, 4, lambda: api_get(f"/v1/collections/{slug}"))
        floors = cached("floors:" + slug, 10, lambda: api_get(f"/v1/collections/{slug}/floors"))
        try:
            bds = cached("backdrops:" + slug, 15, lambda: api_get(f"/v1/collections/{slug}/backdrops"))
        except Exception:
            bds = {}
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 502
    floor_models = {str(m.get("name")): m for m in (floors.get("models") or []) if m.get("name")}
    models = []
    for m in info.get("models") or []:
        name = m.get("name")
        if not name:
            continue
        flm = floor_models.get(name) or {}
        floor = _f(flm.get("price"))
        rpm = m.get("rarity_per_mille")
        models.append({
            "name": name,
            "slug": m.get("slug") or "",
            "rarity_pct": round(rpm / 10.0, 1) if rpm is not None else None,
            "floor_ton": round(floor, 2),
            "last_sale_ton": round(_f(m.get("last_sale_price")), 2),
            "still_url": m.get("still_url") or "",
        })
    models.sort(key=lambda x: (x["floor_ton"] or 999999, x["name"] or ""))
    backdrops = []
    for b in bds.get("backdrops") or []:
        if not b.get("name"):
            continue
        fl = b.get("floor") or {}
        rp = b.get("rarity_percent")
        backdrops.append({
            "name": b.get("name"),
            "slug": b.get("slug") or "",
            "rarity_pct": _f(rp) if rp not in (None, "") else None,
            "items": int(_f(b.get("items"))),
            "floor_ton": round(_f(fl.get("price")), 2),
        })
    backdrops.sort(key=lambda x: (x["floor_ton"] or 999999, x["name"] or ""))
    symbols = []
    for s in floors.get("symbols") or []:
        if not s.get("name"):
            continue
        symbols.append({"name": s.get("name"), "floor_ton": round(_f(s.get("price")), 2)})
    symbols.sort(key=lambda x: (x["floor_ton"] or 999999, x["name"] or ""))
    gift = {"slug": slug, "name": info.get("name") or slug, "image": info.get("still_url") or ""}
    try:
        for c in cached("collections", 4, fetch_all_collections):
            if c.get("slug") == slug:
                g = decorate_collection(c)
                gift = {"slug": g.get("slug") or slug, "name": g.get("name") or gift["name"],
                        "image": g.get("image") or gift["image"], "floor_ton": g.get("floor_ton") or 0}
                break
    except Exception:
        pass
    return jsonify({
        "ok": True, "slug": slug, "gift": gift, "models": models,
        "backdrops": backdrops, "symbols": symbols,
        "rates": rates(), "updated_text": _msk_now().strftime("%H:%M:%S"),
    })


def get_db():
    return _DB()


def init_db():
    db = get_db()
    pk = "SERIAL PRIMARY KEY" if USE_PG else "INTEGER PRIMARY KEY AUTOINCREMENT"
    db.execute(f"""
        CREATE TABLE IF NOT EXISTS orders (
            id {pk},
            public_id TEXT UNIQUE,
            created_at TEXT,
            slug TEXT,
            item_name TEXT,
            model TEXT,
            backdrop TEXT,
            platform TEXT,
            serial TEXT,
            base_ton REAL,
            price_ton REAL,
            price_usd REAL,
            price_rub REAL,
            currency TEXT,
            contact TEXT,
            email TEXT,
            method TEXT,
            comment TEXT,
            status TEXT
        )
    """)
    if USE_PG:
        cur = db.execute("SELECT column_name FROM information_schema.columns WHERE table_name='orders'")
        cols = {r["column_name"] for r in cur.fetchall()}
    else:
        cols = {r[1] for r in db.execute("PRAGMA table_info(orders)").fetchall()}
    extra_cols = [
        ("serial", "TEXT"), ("backdrop", "TEXT"), ("platform", "TEXT"), ("base_ton", "REAL"), ("worker_id", "INTEGER"),
        ("base_rub", "REAL"), ("profit_rub", "REAL"), ("worker_fee_rub", "REAL"),
        ("taken_at", "TEXT"), ("completed_at", "TEXT"), ("rejected_reason", "TEXT"),
        ("updated_at", "TEXT"), ("source", "TEXT"), ("email", "TEXT"),
        ("requisite_id", "TEXT"), ("requisites_text", "TEXT"), ("items_json", "TEXT"),
        ("confirm_token", "TEXT"), ("payment_provider", "TEXT"), ("payment_id", "TEXT"),
        ("payment_url", "TEXT"), ("payment_status", "TEXT"), ("payment_method_code", "INTEGER"),
        ("ref_code", "TEXT"),
    ]
    for col, typ in extra_cols:
        if col not in cols:
            db.execute(f"ALTER TABLE orders ADD COLUMN {col} {typ}")
    db.execute(f"""
        CREATE TABLE IF NOT EXISTS workers (
            id {pk},
            name TEXT NOT NULL,
            token TEXT UNIQUE NOT NULL,
            share_pct REAL DEFAULT 30,
            active INTEGER DEFAULT 1,
            created_at TEXT,
            telegram_chat_id TEXT,
            token_expires_at TEXT
        )
    """)
    if USE_PG:
        cur = db.execute("SELECT column_name FROM information_schema.columns WHERE table_name='workers'")
        wcols = {r["column_name"] for r in cur.fetchall()}
    else:
        wcols = {r[1] for r in db.execute("PRAGMA table_info(workers)").fetchall()}
    if "telegram_chat_id" not in wcols:
        db.execute("ALTER TABLE workers ADD COLUMN telegram_chat_id TEXT")
    if "token_expires_at" not in wcols:
        db.execute("ALTER TABLE workers ADD COLUMN token_expires_at TEXT")
    _worker_exp = (datetime.now() + timedelta(days=WORKER_TOKEN_DAYS)).isoformat(timespec="seconds")
    db.execute("UPDATE workers SET token_expires_at=? WHERE token_expires_at IS NULL OR token_expires_at=''", (_worker_exp,))
    db.execute(f"""
        CREATE TABLE IF NOT EXISTS order_events (
            id {pk},
            order_id INTEGER,
            at TEXT,
            actor TEXT,
            action TEXT,
            from_status TEXT,
            to_status TEXT,
            note TEXT
        )
    """)
    db.execute("CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT)")
    db.execute("""
        CREATE TABLE IF NOT EXISTS admin_sessions (
            token TEXT PRIMARY KEY,
            created_at TEXT,
            expires_at TEXT,
            csrf_token TEXT
        )
    """)
    if USE_PG:
        cur = db.execute("SELECT column_name FROM information_schema.columns WHERE table_name='admin_sessions'")
        scols = {r["column_name"] for r in cur.fetchall()}
    else:
        scols = {r[1] for r in db.execute("PRAGMA table_info(admin_sessions)").fetchall()}
    if "csrf_token" not in scols:
        db.execute("ALTER TABLE admin_sessions ADD COLUMN csrf_token TEXT")
    db.execute(f"""
        CREATE TABLE IF NOT EXISTS admin_security_log (
            id {pk},
            at TEXT,
            ip TEXT,
            event TEXT,
            detail TEXT,
            user_agent TEXT
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS admin_login_challenges (
            challenge TEXT PRIMARY KEY,
            salt TEXT,
            digest TEXT,
            expires_ts REAL,
            attempts INTEGER DEFAULT 0,
            ip TEXT,
            created_at TEXT
        )
    """)
    db.execute(f"""
        CREATE TABLE IF NOT EXISTS admin_notifications (
            id {pk},
            created_at TEXT,
            kind TEXT,
            order_public_id TEXT,
            text TEXT,
            dedupe_key TEXT UNIQUE
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS cart_sync (
            code TEXT PRIMARY KEY,
            created_at TEXT,
            expires_ts REAL,
            items_json TEXT
        )
    """)
    db.execute(f"""
        CREATE TABLE IF NOT EXISTS ref_links (
            id {pk},
            code TEXT UNIQUE,
            name TEXT,
            wallet TEXT,
            percent REAL DEFAULT 0,
            target TEXT DEFAULT 'bot',
            clicks INTEGER DEFAULT 0,
            created_at TEXT
        )
    """)
    db.execute(f"""
        CREATE TABLE IF NOT EXISTS ref_accruals (
            id {pk},
            link_id INTEGER,
            ref_code TEXT,
            order_public_id TEXT UNIQUE,
            order_amount_rub REAL,
            percent REAL,
            amount_rub REAL,
            created_at TEXT
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS bot_users (
            tg_user_id TEXT PRIMARY KEY,
            chat_id TEXT,
            username TEXT,
            first_name TEXT,
            ref_code TEXT,
            search_until REAL DEFAULT 0,
            created_at TEXT,
            updated_at TEXT
        )
    """)
    # Бот заявок на изменения
    db.execute("""
        CREATE TABLE IF NOT EXISTS cr_friends (
            chat_id TEXT PRIMARY KEY,
            name TEXT,
            username TEXT,
            active INTEGER DEFAULT 1,
            created_at TEXT
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS cr_invites (
            code TEXT PRIMARY KEY,
            created_at TEXT,
            expires_at TEXT,
            used_by TEXT,
            used_at TEXT
        )
    """)
    db.execute(f"""
        CREATE TABLE IF NOT EXISTS cr_requests (
            id {pk},
            chat_id TEXT,
            author_name TEXT,
            area TEXT,
            priority TEXT,
            text TEXT,
            status TEXT DEFAULT 'new',
            created_at TEXT,
            updated_at TEXT
        )
    """)
    db.execute(f"""
        CREATE TABLE IF NOT EXISTS cr_comments (
            id {pk},
            request_id INTEGER,
            author TEXT,
            text TEXT,
            created_at TEXT
        )
    """)
    db.commit()
    db.close()


def get_setting(key, default=None):
    db = get_db()
    row = db.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    db.close()
    return row["value"] if row else default


def set_setting(key, value):
    db = get_db()
    db.execute("INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
               (key, str(value)))
    db.commit()
    db.close()


DEFAULT_PREMIUM_TEXT = "3 месяца | 1990\n6 месяцев | 3490\n12 месяцев | 5990"
DEFAULT_STARS_TEXT = "50 звёзд | 95\n100 звёзд | 190\n250 звёзд | 450\n500 звёзд | 850\n1000 звёзд | 1650"


def _parse_price_products(text):
    out = []
    for line in str(text or "").splitlines():
        line = line.strip()
        if not line:
            continue
        parts = re.split(r"\s*[|;]\s*", line, maxsplit=1)
        if len(parts) != 2:
            continue
        title = parts[0].strip()[:120]
        val = parts[1].replace(",", ".").replace("₽", "").replace(" ", "").strip()
        try:
            price = float(val)
        except (TypeError, ValueError):
            continue
        if title and price >= 0:
            out.append({"title": title, "price_rub": round(price, 2)})
    return out[:30]


def _shop_extra_config():
    return {
        "premium": _parse_price_products(get_setting("premium_plans_text", DEFAULT_PREMIUM_TEXT)),
        "stars": _parse_price_products(get_setting("star_packages_text", DEFAULT_STARS_TEXT)),
    }


def _clean_ref_code(value):
    raw = str(value or "").strip()
    if raw.lower().startswith("ref_"):
        raw = raw[4:]
    return re.sub(r"[^A-Za-z0-9_-]", "", raw)[:40]


def _accrue_ref_commission(db, row):
    try:
        code = _clean_ref_code(_row_val(row, "ref_code", ""))
        public_id = str(_row_val(row, "public_id", "") or "")
        if not code or not public_id:
            return
        link = db.execute("SELECT * FROM ref_links WHERE code=?", (code,)).fetchone()
        if not link:
            return
        if db.execute("SELECT 1 FROM ref_accruals WHERE order_public_id=?", (public_id,)).fetchone():
            return
        amount = float(_row_val(row, "price_rub", 0) or 0)
        pct = float(link["percent"] or 0)
        commission = round(max(amount, 0) * max(min(pct, 100.0), 0.0) / 100.0, 2)
        db.execute(
            "INSERT INTO ref_accruals (link_id, ref_code, order_public_id, order_amount_rub, percent, amount_rub, created_at) "
            "VALUES (?,?,?,?,?,?,?)",
            (link["id"], code, public_id, amount, pct, commission,
             datetime.now().isoformat(timespec="seconds")),
        )
    except Exception as exc:
        print("ref accrual error:", exc)


def _broadcast_market(chat_ids, text, photo_url="", button_text="", button_url=""):
    token = MARKET_BOT_TOKEN
    if not token:
        return
    kb = None
    if button_text and button_url and (button_url.startswith("http://") or button_url.startswith("https://")):
        kb = {"inline_keyboard": [[{"text": button_text[:60], "url": button_url[:500]}]]}
    for chat_id in chat_ids:
        try:
            if photo_url and (photo_url.startswith("http://") or photo_url.startswith("https://")):
                payload = {"chat_id": str(chat_id), "photo": photo_url[:1000], "caption": str(text)[:1024]}
                method = "sendPhoto"
            else:
                payload = {"chat_id": str(chat_id), "text": str(text)[:4096], "disable_web_page_preview": True}
                method = "sendMessage"
            if kb:
                payload["reply_markup"] = kb
            req = urllib.request.Request(
                "https://api.telegram.org/bot" + token + "/" + method,
                data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                headers={"Content-Type": "application/json", "User-Agent": UA},
            )
            with urllib.request.urlopen(req, timeout=15) as r:
                r.read()
        except Exception as exc:
            print("broadcast error:", chat_id, exc)
        time.sleep(0.06)


def _hash_pw(pw):
    salt = secrets.token_hex(16)
    dk = hashlib.pbkdf2_hmac("sha256", pw.encode("utf-8"), salt.encode("ascii"), ADMIN_PBKDF2_ITERS)
    return f"pbkdf2_sha256${ADMIN_PBKDF2_ITERS}${salt}${dk.hex()}"


def _verify_pw_hash(pw, stored):
    stored = str(stored or "")
    if stored.startswith("pbkdf2_sha256$"):
        try:
            _, iters, salt, digest = stored.split("$", 3)
            dk = hashlib.pbkdf2_hmac("sha256", pw.encode("utf-8"), salt.encode("ascii"), int(iters))
            return secrets.compare_digest(dk.hex(), digest)
        except Exception:
            return False
    legacy = hashlib.sha256(("vanormous::" + pw).encode("utf-8")).hexdigest()
    return secrets.compare_digest(legacy, stored)


def _admin_password_configured():
    return bool((os.environ.get("ADMIN_PASSWORD") or "").strip()) or bool(get_setting("admin_password_hash"))


def _admin_password_ok(pw):
    env_pw = os.environ.get("ADMIN_PASSWORD") or ""
    if env_pw:
        return secrets.compare_digest(str(pw), env_pw)
    stored = get_setting("admin_password_hash")
    if not stored:
        return False
    if _verify_pw_hash(pw, stored):
        if not str(stored).startswith("pbkdf2_sha256$"):
            try:
                set_setting("admin_password_hash", _hash_pw(pw))
            except Exception:
                pass
        return True
    return False


_login_events = {}
_login_lock = threading.Lock()


def _client_ip():
    xff = request.headers.get("X-Forwarded-For") or ""
    parts = [p.strip() for p in xff.split(",") if p.strip()]
    if parts:
        return parts[-1][:80]
    return (request.remote_addr or "unknown")[:80]


def _login_retry_after(bucket, limit, window):
    now = time.time()
    with _login_lock:
        arr = _login_events.get(bucket)
        if not arr:
            return 0
        arr[:] = [t for t in arr if now - t < window]
        if not arr:
            _login_events.pop(bucket, None)
            return 0
        if len(arr) >= limit:
            return max(1, int(window - (now - arr[0])) + 1)
    return 0


def _login_record(bucket, window=LOGIN_FAIL_WINDOW):
    now = time.time()
    with _login_lock:
        arr = _login_events.setdefault(bucket, [])
        arr.append(now)
        if len(arr) > 100:
            del arr[:-100]


def _login_clear(bucket):
    with _login_lock:
        _login_events.pop(bucket, None)


def _admin_token():
    return (request.cookies.get("admin_session") or "").strip()


def _admin_session():
    t = _admin_token()
    if not t:
        return None
    db = get_db()
    row = db.execute(
        "SELECT token, expires_at, csrf_token FROM admin_sessions WHERE token=?", (t,)
    ).fetchone()
    db.close()
    if not row:
        return None
    try:
        if not str(row["csrf_token"] or ""):
            return None
        if datetime.fromisoformat(row["expires_at"]) <= datetime.now():
            return None
    except Exception:
        return None
    return row


def _admin_check():
    return _admin_session() is not None


def _admin_guard():
    session = _admin_session()
    if not session:
        return jsonify({"ok": False, "error": "Требуется вход администратора"}), 401
    if request.method not in ("GET", "HEAD", "OPTIONS"):
        supplied = (request.headers.get("X-CSRF-Token") or "").strip()
        stored = str(session["csrf_token"] or "")
        if not supplied or not stored or not secrets.compare_digest(supplied, stored):
            _admin_audit("csrf_failed", request.path)
            return jsonify({"ok": False, "error": "Неверный CSRF-токен. Обновите страницу."}), 403
    return None


def _admin_audit(event, detail="", ip=None):
    try:
        db = get_db()
        db.execute(
            "INSERT INTO admin_security_log (at, ip, event, detail, user_agent) VALUES (?,?,?,?,?)",
            (
                datetime.now().isoformat(timespec="seconds"),
                (ip or _client_ip())[:80],
                str(event or "")[:60],
                str(detail or "")[:300],
                (request.headers.get("User-Agent") or "")[:300],
            ),
        )
        db.commit()
        db.close()
    except Exception:
        pass


def _admin_code_digest(salt, code):
    return hashlib.sha256((str(salt) + ":" + str(code)).encode("utf-8")).hexdigest()


def _admin_2fa_send_code(code, ip):
    if not _telegram_admin_chats() or not _telegram_token():
        return False
    text = (
        "🔐 Вход в админ-панель Vanormous\n\n"
        "Код: " + str(code) + "\n"
        "Действует 5 минут.\n"
        "IP: " + str(ip) + "\n\n"
        "Если это не вы — смените пароль."
    )
    return _telegram_send_admins(text)


def _admin_notify_login(ip):
    if not _telegram_admin_chats() or not _telegram_token():
        return
    ua = (request.headers.get("User-Agent") or "—")[:120]
    text = (
        "✅ Вход в админ-панель Vanormous\n"
        "Время: " + _msk_now().strftime("%d.%m.%Y %H:%M:%S") + " МСК\n"
        "IP: " + str(ip) + "\n"
        "Устройство: " + ua + "\n\n"
        "Если это не вы — смените пароль."
    )
    _telegram_send_admins(text)


def _admin_create_session():
    token = secrets.token_urlsafe(32)
    csrf = secrets.token_urlsafe(32)
    now = datetime.now()
    expires = now + timedelta(seconds=ADMIN_SESSION_SECONDS)
    now_iso = now.isoformat(timespec="seconds")
    db = get_db()
    db.execute("DELETE FROM admin_sessions WHERE expires_at <= ?", (now_iso,))
    db.execute(
        "INSERT INTO admin_sessions (token, created_at, expires_at, csrf_token) VALUES (?,?,?,?)",
        (token, now_iso, expires.isoformat(timespec="seconds"), csrf),
    )
    db.execute(
        "DELETE FROM admin_sessions WHERE token NOT IN "
        "(SELECT token FROM admin_sessions ORDER BY created_at DESC LIMIT 20)"
    )
    db.commit()
    db.close()
    return token, csrf, expires.isoformat(timespec="seconds")


def _set_admin_cookies(resp, token, csrf):
    max_age = ADMIN_SESSION_SECONDS
    resp.set_cookie(
        "admin_session", token, httponly=True, secure=COOKIE_SECURE,
        samesite="Lax", max_age=max_age, path="/",
    )
    resp.set_cookie(
        "admin_csrf", csrf, httponly=False, secure=COOKIE_SECURE,
        samesite="Lax", max_age=max_age, path="/",
    )


def _clear_admin_cookies(resp):
    resp.delete_cookie("admin_session", httponly=True, secure=COOKIE_SECURE, samesite="Lax", path="/")
    resp.delete_cookie("admin_csrf", httponly=False, secure=COOKIE_SECURE, samesite="Lax", path="/")


def _worker_token_expired(w):
    if w is None:
        return True
    try:
        exp = w["token_expires_at"] if "token_expires_at" in w.keys() else None
    except Exception:
        exp = None
    if not exp:
        return True
    try:
        return datetime.fromisoformat(str(exp)) <= datetime.now()
    except Exception:
        return True


def _worker_check():
    t = (request.headers.get("X-Worker-Token") or "").strip()
    if not t:
        return None
    db = get_db()
    row = db.execute("SELECT * FROM workers WHERE token=?", (t,)).fetchone()
    db.close()
    if not row or not row["active"]:
        return None
    if _worker_token_expired(row):
        return None
    return row


def _worker_guard():
    if _worker_check():
        return None
    return jsonify({"ok": False, "error": "Неверный или неактивный токен"}), 401


def _worker_public(w):
    return {"id": w["id"], "name": w["name"], "share_pct": w["share_pct"],
            "active": bool(w["active"]), "token": w["token"],
            "token_expires_at": (w["token_expires_at"] if "token_expires_at" in w.keys() else "") or ""}


def _pick_worker(db):
    row = db.execute(
        "SELECT w.id, (SELECT COUNT(*) FROM orders o WHERE o.worker_id=w.id AND o.status IN (?,?,?)) AS load "
        "FROM workers w WHERE w.active=1 ORDER BY load ASC, w.id ASC LIMIT 1",
        ACTIVE_STATUSES,
    ).fetchone()
    return row["id"] if row else None


_requisite_lock = threading.Lock()


def _requisite_match(req, method_hint):
    hint = (method_hint or "").strip().lower().replace("ё", "е")
    if not hint or hint in ("auto", "авто", "любой", "любая"):
        return True
    meta = (str(req.get("network") or "") + " " + str(req.get("symbol") or "") +
            " " + str(req.get("method") or "")).upper()
    if "сбп" in hint or "sbp" in hint or "руб" in hint or "rub" in hint:
        return req.get("type") == "sbp"
    if "крипт" in hint or "crypto" in hint or "wallet" in hint or "кошел" in hint:
        if "ton" in hint or "тон" in hint:
            return req.get("type") == "crypto" and "TON" in meta
        return req.get("type") == "crypto"
    if "ton" in hint or "тон" in hint:
        return req.get("type") == "crypto" and "TON" in meta
    if "usdt" in hint:
        return req.get("type") == "crypto" and "USDT" in meta
    return True


def _pick_requisite(db, method_hint="auto"):
    reqs = [r for r in PAYMENT_REQUISITES if r.get("active", True)]
    if not reqs:
        return None
    with _requisite_lock:
        row = db.execute("SELECT value FROM settings WHERE key=?", ("payment_rotate_idx",)).fetchone()
        try:
            seq = int(row["value"]) if row else 0
        except Exception:
            seq = 0
        chosen = None
        advance = 1
        for offset in range(len(reqs)):
            idx = (seq + offset) % len(reqs)
            if _requisite_match(reqs[idx], method_hint):
                chosen = reqs[idx]
                advance = offset + 1
                break
        if chosen is None:
            chosen = reqs[seq % len(reqs)]
            advance = 1
        db.execute(
            "INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            ("payment_rotate_idx", str(seq + advance)),
        )
    return chosen


def _requisite_text(req):
    if not req:
        return ""
    if req.get("type") == "sbp":
        parts = ["СБП: номер " + str(req.get("phone") or "—")]
        if req.get("bank"):
            parts.append("банк " + str(req.get("bank")))
        if req.get("recipient"):
            parts.append("получатель " + str(req.get("recipient")))
        return ", ".join(parts)
    network = str(req.get("network") or req.get("symbol") or "").strip()
    prefix = "Крипто" + ((" (" + network + ")") if network else "")
    return prefix + ": адрес " + str(req.get("address") or "—")


def _payment_from_requisite(req, price_rub, price_ton=0.0):
    if not req:
        return {}, "", ""
    text = _requisite_text(req)
    price_rub = round(float(price_rub or 0), 2)
    price_ton = round(float(price_ton or 0), 2)
    if req.get("type") == "sbp":
        amount = int(round(price_rub))
        bank = str(req.get("bank") or "")
        recipient = str(req.get("recipient") or "")
        phone = str(req.get("phone") or "")
        payment = {
            "type": "sbp", "method": "СБП",
            "title": "СБП — " + (bank or "перевод по номеру"),
            "currency": "RUB", "amount": amount, "amount_rub": price_rub,
            "phone": phone, "bank": bank, "recipient": recipient,
            "requisite_id": req.get("id") or "",
            "requisites_text": text,
            "amount_text": f"{amount} ₽",
        }
        message = (f"Переведите {amount} ₽ по СБП на номер {phone} (банк {bank}" +
                   (f", получатель {recipient}" if recipient else "") + ").")
        return payment, text, message
    network = str(req.get("network") or req.get("symbol") or "").strip()
    is_ton = network.upper() == "TON" or str(req.get("method") or "").upper() == "TON"
    address = str(req.get("address") or "")
    if is_ton:
        if price_ton <= 0 and price_rub > 0:
            r = rates()
            ton_rub = float(r.get("ton_usd") or 0) * float(r.get("usd_rub") or 0)
            if ton_rub > 0:
                price_ton = round(price_rub / ton_rub, 2)
        amount_ton = round(price_ton, 2)
        amount_text = f"{amount_ton:.2f}".replace(".", ",") + " TON"
        payment = {
            "type": "crypto", "method": "TON", "title": "TON — кошелёк",
            "currency": "TON", "amount": amount_ton, "amount_rub": price_rub,
            "network": "TON", "wallet": address, "address": address,
            "requisite_id": req.get("id") or "",
            "requisites_text": text, "amount_text": amount_text,
        }
        message = f"Переведите {amount_text} на кошелёк {address} (сеть TON)."
        return payment, text, message
    label = "Крипто" + ((" (" + network + ")") if network else "")
    amount_text = f"{int(round(price_rub))} ₽"
    payment = {
        "type": "crypto", "method": label, "title": label + " — кошелёк",
        "currency": network or "CRYPTO", "amount": price_rub, "amount_rub": price_rub,
        "network": network, "address": address,
        "requisite_id": req.get("id") or "",
        "requisites_text": text, "amount_text": amount_text,
    }
    message = ("Переведите эквивалент " + amount_text + " на кошелёк " +
               ((network + " ") if network else "") + address + ".")
    return payment, text, message


def _log_event(db, order_id, actor, action, from_status, to_status, note=""):
    db.execute(
        "INSERT INTO order_events (order_id, at, actor, action, from_status, to_status, note) VALUES (?,?,?,?,?,?,?)",
        (order_id, datetime.now().isoformat(timespec="seconds"), actor, action, from_status or "",
         to_status or "", note or ""),
    )


def _order_by_public(db, public_id):
    return db.execute("SELECT * FROM orders WHERE public_id=?", (public_id,)).fetchone()


def _row_val(row, key, default=""):
    try:
        if row is not None and key in row.keys():
            value = row[key]
            return default if value is None else value
    except Exception:
        pass
    return default


def _platega_configured():
    return bool(PLATEGA_MERCHANT_ID and PLATEGA_SECRET)


def _platega_method_code(data):
    try:
        code = int(data.get("payment_method_code") or data.get("paymentMethod") or 0)
    except (TypeError, ValueError):
        code = 0
    if code in PLATEGA_METHODS:
        return code
    raw = str(data.get("method") or "").strip().lower()
    if "тон" in raw or "крипт" in raw or "ton" in raw or "crypto" in raw:
        return 13 if 13 in PLATEGA_METHODS else 0
    if "сбп" in raw or "sbp" in raw:
        return 2 if 2 in PLATEGA_METHODS else 0
    return 0


def _platega_request(method, path, payload=None):
    if not _platega_configured():
        return None, "Онлайн-оплата временно недоступна"
    data = None
    headers = {
        "X-MerchantId": PLATEGA_MERCHANT_ID,
        "X-Secret": PLATEGA_SECRET,
        "Accept": "application/json",
        "User-Agent": UA,
    }
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(PLATEGA_API_URL + path, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            raw = resp.read().decode("utf-8", "replace")
        try:
            return (json.loads(raw) if raw else {}), None
        except Exception:
            return None, "Некорректный ответ платёжной системы"
    except urllib.error.HTTPError as exc:
        try:
            err = json.loads(exc.read().decode("utf-8", "replace"))
        except Exception:
            err = {}
        msg = err.get("message") or err.get("error") or ("HTTP " + str(exc.code))
        print("platega api error:", exc.code, msg)
        return None, str(msg)
    except Exception as exc:
        print("platega api error:", exc)
        return None, "Платёжная система недоступна"


def _platega_create_payment(public_id, amount_rub, method_code, token, user_email=""):
    if not _platega_configured():
        return None, "Онлайн-оплата временно недоступна"
    if method_code not in PLATEGA_METHODS:
        return None, "Выберите способ оплаты"
    try:
        amount = round(float(amount_rub or 0), 2)
    except (TypeError, ValueError):
        amount = 0
    if amount <= 0:
        return None, "Неверная сумма заказа"
    base = PUBLIC_BASE_URL
    order_q = urllib.parse.quote(str(public_id))
    token_q = urllib.parse.quote(str(token or ""))
    body = {
        "paymentMethod": int(method_code),
        "paymentDetails": {"amount": amount, "currency": "RUB"},
        "description": "Оплата заказа " + str(public_id),
        "return": base + "/payment-result?order=" + order_q + "&token=" + token_q + "&status=success",
        "failedUrl": base + "/payment-result?order=" + order_q + "&token=" + token_q + "&status=fail",
        "payload": str(public_id),
        "metadata": {"user_email": str(user_email or "").strip()},
    }
    data, err = _platega_request("POST", "/transaction/process", body)
    if err:
        return None, err
    tx_id = str(data.get("transactionId") or data.get("transaction_id") or "").strip()
    redirect = str(data.get("redirect") or data.get("paymentUrl") or "").strip()
    if not tx_id or not redirect:
        return None, "Платёжная система не вернула ссылку на оплату"
    return {
        "transaction_id": tx_id,
        "redirect": redirect,
        "status": str(data.get("status") or "PENDING").upper(),
        "expires_in": str(data.get("expiresIn") or ""),
    }, None


def _platega_get_transaction(transaction_id):
    if not transaction_id:
        return None, "Нет ID платежа"
    return _platega_request("GET", "/transaction/" + urllib.parse.quote(str(transaction_id)))


def _platega_apply_status(db, row, new_payment_status, amount=None, currency=None,
                          tx_id=None, source="Platega", note=""):
    status_upper = str(new_payment_status or "").strip().upper()
    if not status_upper:
        return False, ""
    if amount is not None:
        try:
            amount_f = float(amount)
        except (TypeError, ValueError):
            amount_f = None
        expected = float(row["price_rub"] or 0)
        if amount_f is None or abs(amount_f - expected) > 0.01:
            _log_event(db, row["id"], source, "payment_mismatch", row["status"], row["status"],
                       "Сумма платежа " + str(amount) + " не совпадает с заказом " + str(expected))
            db.commit()
            return False, "amount_mismatch"
    if currency and str(currency).strip().upper() != str(row["currency"] or "RUB").strip().upper():
        _log_event(db, row["id"], source, "payment_currency_mismatch", row["status"], row["status"],
                   "Валюта платежа " + str(currency) + " не совпадает с валютой заказа")
        db.commit()
        return False, "currency_mismatch"
    now = datetime.now().isoformat(timespec="seconds")
    payment_id = str(tx_id or _row_val(row, "payment_id", "") or "")
    db.execute(
        "UPDATE orders SET payment_status=?, payment_id=COALESCE(NULLIF(payment_id,''), ?), updated_at=? WHERE id=?",
        (status_upper, payment_id, now, row["id"]),
    )
    changed = False
    if status_upper == "CONFIRMED":
        # Атомарно подтверждаем заказ один раз, даже если Platega прислала дубли одновременно.
        cur = db.execute(
            "UPDATE orders SET status=?, updated_at=? WHERE id=? AND status NOT IN (?,?,?)",
            (STATUS_PAID, now, row["id"], STATUS_PAID, STATUS_WORK, STATUS_DONE),
        )
        if cur.rowcount and cur.rowcount > 0:
            _log_event(db, row["id"], source, "status", row["status"] or "", STATUS_PAID,
                       note or "Оплата подтверждена через Platega")
            _accrue_ref_commission(db, row)
            changed = True
    elif status_upper == "CANCELED":
        _log_event(db, row["id"], source, "payment_canceled", row["status"], row["status"], note or "Платёж отменён")
    elif status_upper in ("CHARGEBACKED", "DISPUTED", "PARTIALLY_REFUNDED"):
        _log_event(db, row["id"], source, "payment_" + status_upper.lower(), row["status"], row["status"],
                   note or ("Статус платежа Platega: " + status_upper))
    db.commit()
    return changed, ""


def _new_public_id(db):
    for _ in range(10):
        pid = "VN-" + secrets.token_hex(5).upper()
        if not db.execute("SELECT 1 FROM orders WHERE public_id=?", (pid,)).fetchone():
            return pid
    return "VN-" + secrets.token_hex(16).upper()


def _bot_secret_expected():
    return (os.environ.get("BOT_API_SECRET") or "").strip() or TELEGRAM_BOT_TOKEN


def _bot_secret_ok(supplied):
    supplied = (supplied or "").strip()
    if not supplied:
        return False
    candidates = [x for x in (BOT_API_SECRET, TELEGRAM_BOT_TOKEN) if x]
    return any(secrets.compare_digest(supplied, x) for x in candidates)


def _valid_email(value):
    value = (value or "").strip()
    return bool(value) and len(value) <= 254 and re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", value) is not None


def _apply_status(db, order, new_status, actor, note=""):
    old = order["status"] or ""
    now = datetime.now().isoformat(timespec="seconds")
    if new_status == STATUS_DONE:
        fee = 0.0
        if order["worker_id"]:
            w = db.execute("SELECT share_pct FROM workers WHERE id=?", (order["worker_id"],)).fetchone()
            pct = float(w["share_pct"]) if w else DEFAULT_WORKER_SHARE
            fee = round(max(float(order["profit_rub"] or 0), 0.0) * pct / 100.0, 2)
        db.execute("UPDATE orders SET status=?, completed_at=?, worker_fee_rub=?, updated_at=? WHERE id=?",
                   (new_status, now, fee, now, order["id"]))
    elif new_status == STATUS_WORK:
        taken = order["taken_at"] or now
        db.execute("UPDATE orders SET status=?, taken_at=?, updated_at=? WHERE id=?",
                   (new_status, taken, now, order["id"]))
    elif new_status == STATUS_REJECT:
        db.execute("UPDATE orders SET status=?, rejected_reason=?, updated_at=? WHERE id=?",
                   (new_status, (note or "")[:500], now, order["id"]))
    else:
        db.execute("UPDATE orders SET status=?, updated_at=? WHERE id=?", (new_status, now, order["id"]))
    _log_event(db, order["id"], actor, "status", old, new_status, note)


def _parse_ts(value):
    if not value:
        return 0
    try:
        return int(datetime.fromisoformat(str(value)).timestamp())
    except Exception:
        return 0


def _msk_now():
    return datetime.now(timezone.utc) + timedelta(hours=3)


def _msk_date(value):
    ts = _parse_ts(value)
    if not ts:
        return ""
    return (datetime.fromtimestamp(ts, timezone.utc) + timedelta(hours=3)).strftime("%Y-%m-%d")


def _fmt_msk(value):
    ts = _parse_ts(value)
    if not ts:
        return "—"
    return (datetime.fromtimestamp(ts, timezone.utc) + timedelta(hours=3)).strftime("%d.%m.%Y %H:%M МСК")


def _safe_item_thumb(value):
    value = str(value or "").strip()[:1000]
    if not value:
        return ""
    if value.startswith("/static/"):
        return value
    if value.startswith("https://") or value.startswith("http://"):
        return value
    return ""


def _thumb_for_slug(slug):
    slug = re.sub(r"[^a-zA-Z0-9_-]", "", str(slug or ""))
    if slug and os.path.isfile(os.path.join(STATIC_DIR, "thumbs", slug + ".webp")):
        return "/static/thumbs/" + slug + ".webp"
    return ""


def _normalize_order_items(items):
    out = []
    if not isinstance(items, list):
        return out
    for it in items:
        if not isinstance(it, dict):
            continue
        rec = dict(it)
        thumb = _safe_item_thumb(
            rec.get("thumb") or rec.get("image") or rec.get("art") or rec.get("thumb_url")
        )
        if not thumb:
            thumb = _thumb_for_slug(rec.get("slug"))
        rec["thumb"] = thumb
        out.append(rec)
    return out


def _clean_cart_item(raw):
    if not isinstance(raw, dict):
        return None
    name = str(raw.get("item_name") or raw.get("gift_name") or raw.get("title") or "").strip()[:200]
    if not name:
        return None
    def _num(key):
        try:
            return float(raw.get(key) or 0)
        except (TypeError, ValueError):
            return 0.0
    colors = raw.get("colors") if isinstance(raw.get("colors"), dict) else {}
    safe_colors = {}
    for k, v in list(colors.items())[:20]:
        safe_colors[str(k)[:40]] = str(v)[:120]
    return {
        "id": str(raw.get("id") or "")[:100],
        "slug": str(raw.get("slug") or "")[:80],
        "item_name": name,
        "gift_name": str(raw.get("gift_name") or name)[:200],
        "serial": str(raw.get("serial") or "")[:40],
        "model": str(raw.get("model") or "")[:200],
        "model_display": str(raw.get("model_display") or "")[:260],
        "backdrop": str(raw.get("backdrop") or "")[:120],
        "platform": str(raw.get("platform") or "")[:60],
        "symbol": str(raw.get("symbol") or "")[:80],
        "thumb": _safe_item_thumb(raw.get("thumb") or raw.get("image") or raw.get("art")),
        "colors": safe_colors,
        "base_ton": _num("base_ton"),
        "price_ton": _num("price_ton"),
        "price_usd": _num("price_usd"),
        "price_rub": _num("price_rub"),
    }


def _order_json(row):
    d = dict(row)
    d.pop("confirm_token", None)
    d["order_id"] = d.get("public_id")
    d["worker_fee_rub"] = round(float(d.get("worker_fee_rub") or 0), 2)
    d["profit_rub"] = round(float(d.get("profit_rub") or 0), 2)
    d["base_rub"] = round(float(d.get("base_rub") or 0), 2)
    created_ts = _parse_ts(d.get("created_at"))
    d["created_ts"] = created_ts
    d["payment_deadline_ts"] = created_ts + PAYMENT_MINUTES * 60 if created_ts else 0
    d["taken_ts"] = _parse_ts(d.get("taken_at"))
    d["completed_ts"] = _parse_ts(d.get("completed_at"))
    d["updated_ts"] = _parse_ts(d.get("updated_at"))
    d["source"] = d.get("source") or "site"
    d["requisite_id"] = d.get("requisite_id") or ""
    d["requisites_text"] = d.get("requisites_text") or ""
    d["payment_provider"] = d.get("payment_provider") or ""
    d["payment_id"] = d.get("payment_id") or ""
    d["payment_url"] = d.get("payment_url") or ""
    d["payment_status"] = d.get("payment_status") or ""
    try:
        d["payment_method_code"] = int(d.get("payment_method_code") or 0)
    except (TypeError, ValueError):
        d["payment_method_code"] = 0
    raw_items = d.get("items_json")
    try:
        parsed_items = json.loads(raw_items) if raw_items else []
    except Exception:
        parsed_items = []
    d["items"] = _normalize_order_items(parsed_items)
    d["image"] = (d["items"][0].get("thumb") if d["items"] else "") or _thumb_for_slug(d.get("slug"))
    return d


# ================== УВЕДОМЛЕНИЯ (E-MAIL + TELEGRAM) ==================

def _smtp_configured():
    return bool(SMTP_HOST and SMTP_USER and SMTP_PASS and ORDER_EMAIL_TO)


def _email_configured():
    return bool(ORDER_EMAIL_TO and (RESEND_API_KEY or _smtp_configured()))


def _email_provider():
    if RESEND_API_KEY and ORDER_EMAIL_TO:
        return "resend"
    if _smtp_configured():
        return "smtp"
    return ""


def _telegram_token():
    if TELEGRAM_BOT_TOKEN:
        return TELEGRAM_BOT_TOKEN
    if BOT_API_SECRET and re.match(r"^\d+:[A-Za-z0-9_-]{20,}$", BOT_API_SECRET):
        return BOT_API_SECRET
    return ""


def _telegram_admin_chats():
    raw = TELEGRAM_ADMIN_CHAT_IDS or ",".join(DEFAULT_TELEGRAM_ADMIN_CHAT_IDS)
    if TELEGRAM_ADMIN_CHAT_ID:
        raw = TELEGRAM_ADMIN_CHAT_ID + "," + raw
    ids = []
    for part in str(raw or "").split(","):
        chat_id = part.strip()
        if re.match(r"^-?\d{5,20}$", chat_id) and chat_id not in ids:
            ids.append(chat_id)
    return ids


def _telegram_admin_chat():
    ids = _telegram_admin_chats()
    return ids[0] if ids else ""


def _send_email_sync(subject, body):
    try:
        msg = EmailMessage()
        msg["Subject"] = subject
        msg["From"] = SMTP_FROM
        msg["To"] = ORDER_EMAIL_TO
        msg.set_content(body)
        if SMTP_PORT == 465:
            with smtplib.SMTP_SSL(SMTP_HOST, SMTP_PORT, timeout=25) as s:
                s.login(SMTP_USER, SMTP_PASS)
                s.send_message(msg)
        else:
            with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=25) as s:
                s.starttls()
                s.login(SMTP_USER, SMTP_PASS)
                s.send_message(msg)
    except Exception as exc:
        print("email notification error:", exc)


def _send_resend_sync(subject, body):
    try:
        payload = json.dumps({
            "from": EMAIL_FROM,
            "to": [ORDER_EMAIL_TO],
            "subject": subject,
            "text": body,
        }).encode("utf-8")
        req = urllib.request.Request(
            "https://api.resend.com/emails", data=payload,
            headers={"Authorization": "Bearer " + RESEND_API_KEY,
                     "Content-Type": "application/json", "User-Agent": UA})
        with urllib.request.urlopen(req, timeout=25) as r:
            r.read()
    except Exception as exc:
        print("resend email error:", exc)


def _send_email_async(subject, body):
    if not _email_configured():
        return
    target = _send_resend_sync if RESEND_API_KEY else _send_email_sync
    threading.Thread(target=target, args=(subject, body), daemon=True).start()


def _telegram_send_sync(chat_id, text):
    token = _telegram_token()
    if not token or not chat_id:
        return False
    try:
        payload = json.dumps({"chat_id": str(chat_id), "text": text[:4000], "disable_web_page_preview": True}).encode("utf-8")
        req = urllib.request.Request(
            "https://api.telegram.org/bot" + token + "/sendMessage",
            data=payload, headers={"Content-Type": "application/json", "User-Agent": UA})
        with urllib.request.urlopen(req, timeout=20) as r:
            r.read()
        return True
    except Exception as exc:
        print("telegram notification error:", exc)
        return False


def _telegram_async(chat_id, text):
    if not _telegram_token() or not chat_id:
        return
    threading.Thread(target=_telegram_send_sync, args=(str(chat_id), text), daemon=True).start()


def _telegram_send_admins(text):
    if not _telegram_token():
        return False
    ok = False
    for chat_id in _telegram_admin_chats():
        if _telegram_send_sync(chat_id, text):
            ok = True
    return ok


def _telegram_async_admins(text):
    for chat_id in _telegram_admin_chats():
        _telegram_async(chat_id, text)


def _telegram_api_call(method, params=None):
    token = _telegram_token()
    if not token:
        return None, "token_not_configured"
    url = "https://api.telegram.org/bot" + token + "/" + method
    if params:
        url += "?" + urllib.parse.urlencode(params)
    try:
        req = urllib.request.Request(url, headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=10) as r:
            j = json.loads(r.read().decode("utf-8", "replace"))
        if not j.get("ok"):
            return None, str(j.get("description") or "telegram_error")[:160]
        return j.get("result") or {}, ""
    except urllib.error.HTTPError as exc:
        try:
            j = json.loads(exc.read().decode("utf-8", "replace"))
            return None, str(j.get("description") or "http_error")[:160]
        except Exception:
            return None, "http_error"
    except Exception:
        return None, "network_error"


def _order_notify_text(o):
    items = o.get("items") or []
    lines = ["Заказ " + str(o.get("public_id") or "")]
    if isinstance(items, list) and len(items) > 1:
        lines.append("Состав заказа:")
        for it in items[:30]:
            lines.append(" • " + str(it.get("item_name") or "—") +
                         ((" · #" + str(it.get("serial"))) if it.get("serial") else "") +
                         ((" · фон: " + str(it.get("backdrop"))) if it.get("backdrop") else "") +
                         ((" · площадка: " + str(it.get("platform"))) if it.get("platform") else "") +
                         " — " + str(it.get("price_rub") or 0) + " ₽")
    else:
        lines.append("Товар: " + str(o.get("item_name") or "—") + ((" · " + str(o.get("model"))) if o.get("model") else "") +
                     ((" · фон: " + str(o.get("backdrop"))) if o.get("backdrop") else "") +
                     ((" · площадка: " + str(o.get("platform"))) if o.get("platform") else "") +
                     ((" · №" + str(o.get("serial"))) if o.get("serial") else ""))
    lines.extend([
        "Цена: " + str(o.get("price_rub") or 0) + " ₽ / " + str(o.get("price_ton") or 0) + " TON",
        "Оплата: " + str(o.get("method") or "—") + " (" + str(o.get("currency") or "") + ")",
        "Клиент: " + str(o.get("contact") or "—"),
        "E-mail: " + str(o.get("email") or "—"),
    ])
    if o.get("worker_name"):
        lines.append("Работник: " + str(o.get("worker_name")))
    if o.get("requisites_text"):
        lines.append("Реквизиты оплаты: " + str(o.get("requisites_text")))
    if o.get("comment"):
        lines.append("Комментарий: " + str(o.get("comment")))
    lines.append("Создан: " + _fmt_msk(o.get("created_at")))
    return "\n".join(lines)


def _worker_name(db, worker_id):
    if not worker_id:
        return ""
    row = db.execute("SELECT name FROM workers WHERE id=?", (worker_id,)).fetchone()
    if not row:
        return ""
    try:
        return str(row["name"] or "")
    except Exception:
        return str(getattr(row, "name", "") or "")


def _admin_notify(kind, order_public_id, text, dedupe_key=None):
    try:
        db = get_db()
        key = str(dedupe_key or (str(kind) + ":" + str(order_public_id)))[:200]
        exists = db.execute("SELECT 1 FROM admin_notifications WHERE dedupe_key=?", (key,)).fetchone()
        if not exists:
            db.execute(
                "INSERT INTO admin_notifications (created_at, kind, order_public_id, text, dedupe_key) VALUES (?,?,?,?,?)",
                (datetime.now().isoformat(timespec="seconds"), str(kind or "")[:40],
                 str(order_public_id or "")[:80], str(text or "")[:1500], key),
            )
            db.commit()
        db.close()
    except Exception as exc:
        print("admin notification error:", exc)


def _notify_new_order(o, worker_chat_id=None, worker_name="", dedupe_key=None):
    od = dict(o or {})
    if worker_name and not od.get("worker_name"):
        od["worker_name"] = worker_name
    public_id = str(od.get("public_id") or "")
    item_name = str(od.get("item_name") or "Заказ")
    price_rub = od.get("price_rub") or 0
    contact = str(od.get("contact") or "—")
    worker = str(worker_name or od.get("worker_name") or "")
    text = _order_notify_text(od)
    if worker:
        admin_title = "Назначен заказ"
        subject = "Назначен заказ " + public_id + " — Vanormous"
    else:
        admin_title = "Новый заказ"
        subject = "Новый заказ " + public_id + " — Vanormous"
    _send_email_async(subject, text)
    _telegram_async_admins(admin_title + "\n\n" + text)
    if worker_chat_id:
        _telegram_async(worker_chat_id, "Вам назначен заказ\n\n" + text)
    admin_text = (
        admin_title + " " + public_id + " — " + item_name + " · " + str(price_rub) + " ₽ · клиент " + contact +
        (" · работник: " + worker if worker else " · работник не назначен")
    )
    _admin_notify(
        "order_assigned" if worker else "order_new", public_id, admin_text,
        dedupe_key=(dedupe_key or (("order_assigned:" if worker else "order_new:") + public_id)),
    )


def _notify_payment_confirmed(o, worker_chat_id=None, label="клиент подтвердил оплату", worker_name=""):
    od = dict(o or {})
    if worker_name and not od.get("worker_name"):
        od["worker_name"] = worker_name
    public_id = str(od.get("public_id") or "")
    text = _order_notify_text(od) + "\n\nСтатус: " + str(label) + "."
    _send_email_async("Заказ " + public_id + " оплачен — Vanormous", text)
    _telegram_async_admins("Оплата подтверждена\n\n" + text)
    if worker_chat_id:
        _telegram_async(worker_chat_id, "Оплата подтверждена\n\n" + text)
    item_name = str(od.get("item_name") or "Заказ")
    worker = str(worker_name or od.get("worker_name") or "")
    admin_text = (
        "Заказ " + public_id + " оплачен — " + item_name + " · " + str(od.get("price_rub") or 0) +
        " ₽ · клиент " + str(od.get("contact") or "—") + (" · работник: " + worker if worker else "")
    )
    _admin_notify("order_paid", public_id, admin_text, dedupe_key="order_paid:" + public_id)


def _notify_worker_status(o, action, worker_name, note=""):
    verb = {"complete": "выполнен", "reject": "отклонён", "accept": "взят в работу"}.get(action, action)
    text = "Заказ " + str(o.get("public_id") or "") + " " + verb + " работником «" + str(worker_name) + "»."
    if note:
        text += "\nПримечание: " + note
    text += "\n" + _order_notify_text(o)
    _telegram_async_admins(text)


def _worker_chat_id(db, worker_id):
    if not worker_id:
        return None
    w = db.execute("SELECT telegram_chat_id FROM workers WHERE id=?", (worker_id,)).fetchone()
    if not w:
        return None
    try:
        return w["telegram_chat_id"]
    except Exception:
        return w.telegram_chat_id if hasattr(w, "telegram_chat_id") else None


@app.post("/api/order")
def api_order():
    order_bucket = "order:" + _client_ip()
    wait = _login_retry_after(order_bucket, 20, LOGIN_FAIL_WINDOW)
    if wait:
        resp = jsonify({"ok": False, "error": "Слишком много попыток оформления. Попробуйте позже."})
        resp.status_code = 429
        resp.headers["Retry-After"] = str(wait)
        return resp
    _login_record(order_bucket)
    data = request.get_json(force=True, silent=True) or {}
    contact = (data.get("contact") or "").strip()
    if len(contact) < 2:
        return jsonify({"ok": False, "error": "Укажите контакт для связи"}), 400
    email = (data.get("email") or "").strip()[:254]
    if email and not _valid_email(email):
        return jsonify({"ok": False, "error": "Укажите корректный e-mail"}), 400
    raw_items = data.get("items")
    items = []
    if isinstance(raw_items, list):
        for raw in raw_items[:50]:
            if not isinstance(raw, dict):
                continue
            it_name = (raw.get("item_name") or raw.get("title") or raw.get("gift_name") or "").strip()[:200]
            if not it_name:
                continue
            try:
                it_base_ton = float(raw.get("base_ton") or 0)
                it_price_ton = float(raw.get("price_ton") or 0)
                it_price_usd = float(raw.get("price_usd") or 0)
                it_price_rub = float(raw.get("price_rub") or 0)
            except (TypeError, ValueError):
                it_base_ton = it_price_ton = it_price_usd = it_price_rub = 0
            items.append({
                "slug": str(raw.get("slug") or "").strip()[:80],
                "item_name": it_name,
                "model": str(raw.get("model") or "").strip()[:200],
                "backdrop": str(raw.get("backdrop") or "").strip()[:120],
                "platform": str(raw.get("platform") or raw.get("venue") or "").strip()[:60],
                "serial": str(raw.get("serial") or "").strip()[:40],
                "thumb": _safe_item_thumb(raw.get("thumb") or raw.get("image") or raw.get("art") or raw.get("thumb_url")),
                "base_ton": it_base_ton,
                "price_ton": it_price_ton,
                "price_usd": it_price_usd,
                "price_rub": it_price_rub,
            })
    if not items:
        name = (data.get("item_name") or "").strip()[:200]
        if not name:
            return jsonify({"ok": False, "error": "Укажите товар и контакт для связи"}), 400
        try:
            it_base_ton = float(data.get("base_ton") or 0)
            it_price_ton = float(data.get("price_ton") or 0)
            it_price_usd = float(data.get("price_usd") or 0)
            it_price_rub = float(data.get("price_rub") or 0)
        except (TypeError, ValueError):
            it_base_ton = it_price_ton = it_price_usd = it_price_rub = 0
        items = [{
            "slug": (data.get("slug") or "").strip()[:80],
            "item_name": name,
            "model": (data.get("model") or "").strip()[:200],
            "backdrop": (data.get("backdrop") or "").strip()[:120],
            "platform": (data.get("platform") or data.get("venue") or "").strip()[:60],
            "serial": str(data.get("serial") or "").strip()[:40],
            "thumb": _safe_item_thumb(data.get("thumb") or data.get("image") or data.get("art") or data.get("thumb_url")),
            "base_ton": it_base_ton,
            "price_ton": it_price_ton,
            "price_usd": it_price_usd,
            "price_rub": it_price_rub,
        }]
    if len(items) == 1:
        it0 = items[0]
        name = it0["item_name"]
        slug = it0["slug"]
        model = it0["model"]
        backdrop = it0["backdrop"]
        platform = it0["platform"]
        serial = it0["serial"]
        base_ton = it0["base_ton"]
        price_ton = it0["price_ton"]
        price_usd = it0["price_usd"]
        price_rub = it0["price_rub"]
    else:
        name = "Корзина: " + "; ".join(
            (it["item_name"] + (" #" + it["serial"] if it["serial"] else "")) for it in items[:4]
        ) + ("…" if len(items) > 4 else "")
        name = name[:300]
        slug = "cart"
        model = ""
        backdrop = "; ".join((it["backdrop"] or "—") for it in items)[:300]
        platform = "; ".join((it["platform"] or "—") for it in items)[:300]
        serial = ""
        base_ton = round(sum(it["base_ton"] for it in items), 4)
        price_ton = round(sum(it["price_ton"] for it in items), 4)
        price_usd = round(sum(it["price_usd"] for it in items), 2)
        price_rub = round(sum(it["price_rub"] for it in items), 2)
    if not price_usd and price_ton:
        price_usd = round(price_ton * rates().get("ton_usd", 0), 2)
    comment = (data.get("comment") or "").strip()[:500]
    method_code = _platega_method_code(data)
    if not _platega_configured():
        return jsonify({"ok": False, "error": "Онлайн-оплата временно недоступна"}), 503
    if method_code not in PLATEGA_METHODS:
        return jsonify({"ok": False, "error": "Выберите способ оплаты"}), 400
    if not (price_rub > 0 and price_rub <= 10_000_000):
        return jsonify({"ok": False, "error": "Неверная сумма заказа"}), 400
    if price_rub > 30000 and method_code != 13:
        return jsonify({"ok": False, "error": "Для заказов свыше 30 000 ₽ доступна только оплата криптовалютой"}), 400
    buyer_id = (data.get("buyer_id") or "").strip()
    if not re.match(r"^[A-Za-z0-9][A-Za-z0-9._-]{7,63}$", buyer_id):
        buyer_id = "vn" + hashlib.sha256(contact.lower().encode("utf-8")).hexdigest()[:24]
    user_email = email if email else (buyer_id + "@mail.ru")
    method = PLATEGA_METHODS[method_code]
    currency = "RUB"
    r = rates()
    ton_rub = r["ton_usd"] * r["usd_rub"]
    base_rub = round(base_ton * ton_rub, 2) if base_ton else round(price_rub / 1.0, 2)
    profit_rub = round(price_rub - base_rub, 2) if price_rub else 0.0

    db = get_db()
    ref_code = _clean_ref_code(data.get("ref_code"))
    if ref_code and not db.execute("SELECT 1 FROM ref_links WHERE code=?", (ref_code,)).fetchone():
        ref_code = ""
    public_id = _new_public_id(db)
    confirm_token = secrets.token_urlsafe(32)
    payment_data, pay_err = _platega_create_payment(public_id, price_rub, method_code, confirm_token, user_email)
    if pay_err or not payment_data:
        db.close()
        return jsonify({"ok": False, "error": "Не удалось создать платёж. Попробуйте позже."}), 502
    tx_id = payment_data["transaction_id"]
    payment_url = payment_data["redirect"]
    payment_status = payment_data["status"]
    payment_note = "Platega — " + method + " · " + payment_url
    worker_id = _pick_worker(db)
    now = datetime.now().isoformat(timespec="seconds")
    insert_order_sql = (
        "INSERT INTO orders (created_at, public_id, confirm_token, slug, item_name, model, backdrop, platform, serial, base_ton, price_ton, price_usd, price_rub, currency, contact, email, method, comment, status, worker_id, base_rub, profit_rub, worker_fee_rub, updated_at, requisite_id, requisites_text, items_json, source, payment_provider, payment_id, payment_url, payment_status, payment_method_code, ref_code)"
        " VALUES (" + ", ".join(["?"] * 34) + ")"
    )
    oid = db.insert_id(
        insert_order_sql,
        (now, public_id, confirm_token, slug, name, model, backdrop, platform, serial, base_ton,
         price_ton, price_usd, price_rub, currency, contact, email, method, comment, STATUS_NEW,
         worker_id, base_rub, profit_rub, 0.0, now, "", payment_note,
         json.dumps(items, ensure_ascii=False), "site", "platega", tx_id, payment_url,
         payment_status, method_code, ref_code),
    )
    _log_event(db, oid, "Клиент", "created", "", STATUS_NEW, "Заказ оформлен, платёж Platega " + tx_id)
    db.commit()
    worker_chat = _worker_chat_id(db, worker_id)
    worker_name = _worker_name(db, worker_id)
    db.close()
    message = "Заказ создан. Вы будете перенаправлены на защищённую страницу оплаты Platega. После оплаты заказ подтверждается автоматически."
    _notify_new_order({
        "public_id": public_id, "item_name": name, "model": model, "backdrop": backdrop, "platform": platform,
        "serial": serial, "price_rub": price_rub, "price_ton": price_ton, "method": method,
        "currency": currency, "contact": contact, "email": email, "comment": comment,
        "created_at": now, "requisites_text": payment_note, "items": items,
    }, worker_chat, worker_name)
    created_ts = _parse_ts(now)
    return jsonify({
        "ok": True,
        "order_id": public_id,
        "confirm_token": confirm_token,
        "status": STATUS_NEW,
        "method": method,
        "currency": currency,
        "amount_rub": price_rub,
        "payment_url": payment_url,
        "transaction_id": tx_id,
        "payment_status": payment_status,
        "message": message,
        "items_count": len(items),
        "payment_minutes": PAYMENT_MINUTES,
        "created_ts": created_ts,
        "payment_deadline_ts": created_ts + PAYMENT_MINUTES * 60,
    })


def _notify_confirmed_row(row, worker_chat_id=None, worker_name=""):
    if not row:
        return
    _notify_payment_confirmed({
        "public_id": row["public_id"], "item_name": row["item_name"], "model": row["model"],
        "backdrop": _row_val(row, "backdrop", ""), "platform": _row_val(row, "platform", ""),
        "serial": row["serial"], "price_rub": row["price_rub"], "price_ton": row["price_ton"],
        "method": row["method"], "currency": row["currency"], "contact": row["contact"],
        "email": _row_val(row, "email", ""), "requisites_text": _row_val(row, "requisites_text", ""),
        "comment": row["comment"], "created_at": row["created_at"],
        "payment_id": _row_val(row, "payment_id", ""),
        "worker_name": worker_name or _row_val(row, "worker_name", ""),
    }, worker_chat_id, "оплата подтверждена Platega", worker_name or _row_val(row, "worker_name", ""))


@app.get("/api/order/status")
def api_order_status():
    order_id = (request.args.get("order") or request.args.get("order_id") or "").strip()
    token = (request.args.get("token") or "").strip()
    if not order_id or not token:
        return jsonify({"ok": False, "error": "Не указан номер заказа или токен"}), 400
    db = get_db()
    row = _order_by_public(db, order_id)
    if not row:
        db.close()
        return jsonify({"ok": False, "error": "Заказ не найден"}), 404
    stored = _row_val(row, "confirm_token", "")
    if not stored or not secrets.compare_digest(token, stored):
        db.close()
        return jsonify({"ok": False, "error": "Неверный токен заказа"}), 403
    if _row_val(row, "payment_provider", "") == "platega" and _row_val(row, "payment_id", "") and row["status"] not in (STATUS_PAID, STATUS_WORK, STATUS_DONE):
        tx_data, tx_err = _platega_get_transaction(_row_val(row, "payment_id", ""))
        if tx_data:
            pdet = tx_data.get("paymentDetails") or {}
            changed, apply_err = _platega_apply_status(
                db, row, tx_data.get("status"), amount=pdet.get("amount"), currency=pdet.get("currency"),
                tx_id=_row_val(row, "payment_id", ""), source="Platega",
                note="Статус получен через API Platega",
            )
            if changed:
                fresh = _order_by_public(db, order_id)
                worker_chat = _worker_chat_id(db, row["worker_id"])
                worker_name = _worker_name(db, row["worker_id"])
                if fresh:
                    _notify_confirmed_row(fresh, worker_chat, worker_name)
            row = _order_by_public(db, order_id)
    out = _order_json(row) if row else {}
    db.close()
    paid = out.get("status") in (STATUS_PAID, STATUS_WORK, STATUS_DONE)
    payment_status = out.get("payment_status", "")
    if paid:
        message = "Оплата подтверждена. Мы передадим подарок в Telegram в ближайшее время."
    elif payment_status == "CANCELED":
        message = "Оплата отменена. Вы можете попробовать снова."
    else:
        message = "Ожидаем подтверждение оплаты от платёжной системы…"
    return jsonify({
        "ok": True, "order_id": order_id, "status": out.get("status"),
        "payment_status": payment_status, "payment_provider": out.get("payment_provider", ""),
        "payment_id": out.get("payment_id", ""), "payment_url": out.get("payment_url", ""),
        "amount_rub": out.get("price_rub"), "price_rub": out.get("price_rub"),
        "price_ton": out.get("price_ton"), "method": out.get("method"),
        "item_name": out.get("item_name", ""), "items": out.get("items") or [],
        "image": out.get("image", ""), "created_ts": out.get("created_ts", 0),
        "paid": paid, "message": message,
    })


@app.post("/api/bot/shop-order")
def api_bot_shop_order():
    data = request.get_json(force=True, silent=True) or {}
    title = str(data.get("title") or data.get("item_name") or "").strip()[:300]
    kind = str(data.get("kind") or "gift").strip()[:40]
    contact = str(data.get("contact") or "").strip()[:200]
    target = "другу" if str(data.get("target") or "") == "friend" else "себе"
    try:
        price_rub = float(data.get("price_rub") or 0)
    except (TypeError, ValueError):
        price_rub = 0.0
    if not title or not contact:
        return jsonify({"ok": False, "error": "Не хватает данных заказа"}), 400
    tg_user_id = re.sub(r"[^0-9]", "", str(data.get("tg_user_id") or ""))[:30]
    username = re.sub(r"[^A-Za-z0-9_]", "", str(data.get("username") or ""))[:64]
    first_name = str(data.get("first_name") or "")[:120]
    db = get_db()
    ref_code = ""
    if tg_user_id:
        bu = db.execute("SELECT ref_code FROM bot_users WHERE tg_user_id=?", (tg_user_id,)).fetchone()
        if bu and bu["ref_code"]:
            ref_code = _clean_ref_code(bu["ref_code"])
    public_id = _new_public_id(db)
    confirm_token = secrets.token_urlsafe(32)
    now = datetime.now().isoformat(timespec="seconds")
    items = [{"slug": kind, "item_name": title, "model": "", "backdrop": "", "platform": "Telegram Bot",
              "serial": "", "thumb": "", "base_ton": 0, "price_ton": 0, "price_usd": 0, "price_rub": price_rub}]
    oid = db.insert_id(
        "INSERT INTO orders (created_at, public_id, confirm_token, slug, item_name, backdrop, platform, price_rub, currency, contact, email, method, comment, status, updated_at, requisites_text, items_json, source, payment_provider, payment_status, ref_code) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (now, public_id, confirm_token, kind, title, "", "Telegram Bot", price_rub, "RUB", contact,
         (username + "@bot") if username else "", "Бот — заявка", f"Кому: {target}; @{username}" if username else f"Кому: {target}",
         STATUS_NEW, now, "", json.dumps(items, ensure_ascii=False), "bot", "bot", "NOT_PAID", ref_code),
    )
    _log_event(db, oid, "Клиент", "created", "", STATUS_NEW, "Заявка из Telegram-бота (" + kind + ")")
    db.commit()
    db.close()
    return jsonify({"ok": True, "order_id": public_id, "status": STATUS_NEW})


@app.get("/api/bot/shop-config")
def api_bot_shop_config():
    return jsonify({"ok": True, **_shop_extra_config()})


@app.post("/api/ref/click")
def api_ref_click():
    data = request.get_json(force=True, silent=True) or {}
    code = _clean_ref_code(data.get("code"))
    if not code:
        return jsonify({"ok": False, "error": "Неверный код"}), 400
    db = get_db()
    link = db.execute("SELECT id FROM ref_links WHERE code=?", (code,)).fetchone()
    if link:
        db.execute("UPDATE ref_links SET clicks=COALESCE(clicks,0)+1 WHERE id=?", (link["id"],))
        db.commit()
    db.close()
    return jsonify({"ok": bool(link)})


@app.post("/api/bot/user/register")
def api_bot_user_register():
    data = request.get_json(force=True, silent=True) or {}
    tg_id = re.sub(r"[^0-9]", "", str(data.get("tg_user_id") or data.get("user_id") or ""))[:30]
    if not tg_id:
        return jsonify({"ok": False, "error": "Не указан пользователь"}), 400
    chat_id = str(data.get("chat_id") or tg_id)[:30]
    username = re.sub(r"[^A-Za-z0-9_]", "", str(data.get("username") or ""))[:64]
    first_name = str(data.get("first_name") or "")[:120]
    start_param = str(data.get("start_param") or data.get("start") or "").strip()
    ref_code = ""
    if start_param.lower().startswith("ref_"):
        ref_code = _clean_ref_code(start_param)
    now = datetime.now().isoformat(timespec="seconds")
    db = get_db()
    if ref_code and not db.execute("SELECT 1 FROM ref_links WHERE code=?", (ref_code,)).fetchone():
        ref_code = ""
    row = db.execute("SELECT * FROM bot_users WHERE tg_user_id=?", (tg_id,)).fetchone()
    if row:
        bound_ref = row["ref_code"] or ref_code
        db.execute(
            "UPDATE bot_users SET chat_id=?, username=?, first_name=?, ref_code=?, updated_at=? WHERE tg_user_id=?",
            (chat_id, username, first_name, bound_ref, now, tg_id),
        )
        if ref_code and not row["ref_code"]:
            db.execute("UPDATE ref_links SET clicks=COALESCE(clicks,0)+1 WHERE code=?", (ref_code,))
        search_until = float(row["search_until"] or 0)
    else:
        bound_ref = ref_code
        search_until = 0.0
        db.execute(
            "INSERT INTO bot_users (tg_user_id, chat_id, username, first_name, ref_code, search_until, created_at, updated_at) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (tg_id, chat_id, username, first_name, ref_code, 0.0, now, now),
        )
        if ref_code:
            db.execute("UPDATE ref_links SET clicks=COALESCE(clicks,0)+1 WHERE code=?", (ref_code,))
    db.commit()
    db.close()
    return jsonify({"ok": True, "tg_user_id": tg_id, "ref_code": bound_ref or "", "search_until": search_until})


@app.post("/api/bot/search-access")
def api_bot_search_access():
    data = request.get_json(force=True, silent=True) or {}
    tg_id = re.sub(r"[^0-9]", "", str(data.get("tg_user_id") or data.get("user_id") or ""))[:30]
    if not tg_id:
        return jsonify({"ok": False, "error": "Не указан пользователь"}), 400
    now_ts = time.time()
    db = get_db()
    row = db.execute("SELECT * FROM bot_users WHERE tg_user_id=?", (tg_id,)).fetchone()
    if not row:
        now = datetime.now().isoformat(timespec="seconds")
        until = now_ts + 2 * 3600
        db.execute(
            "INSERT INTO bot_users (tg_user_id, chat_id, username, first_name, ref_code, search_until, created_at, updated_at) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (tg_id, str(data.get("chat_id") or tg_id)[:30], str(data.get("username") or "")[:64],
             str(data.get("first_name") or "")[:120], "", until, now, now),
        )
        db.commit()
        db.close()
        return jsonify({"ok": True, "allowed": True, "until": until, "remaining": 7200, "started": True})
    until = float(row["search_until"] or 0)
    started = False
    if until <= 0:
        until = now_ts + 2 * 3600
        db.execute("UPDATE bot_users SET search_until=?, updated_at=? WHERE tg_user_id=?",
                   (until, datetime.now().isoformat(timespec="seconds"), tg_id))
        db.commit()
        started = True
    db.close()
    allowed = until > now_ts
    return jsonify({"ok": True, "allowed": allowed, "until": until,
                    "remaining": max(0, int(until - now_ts)), "started": started})


def _ref_link_payload(db, link, now_ts):
    orders_rows = db.execute("SELECT status, price_rub FROM orders WHERE ref_code=?", (link["code"],)).fetchall()
    paid_statuses = (STATUS_PAID, STATUS_WORK, STATUS_DONE)
    paid_rows = [o for o in orders_rows if (o["status"] or "") in paid_statuses]
    acc = db.execute("SELECT COALESCE(SUM(amount_rub),0) AS s FROM ref_accruals WHERE ref_code=?",
                     (link["code"],)).fetchone()
    return {
        "id": link["id"], "code": link["code"], "name": link["name"] or "",
        "wallet": link["wallet"] or "", "percent": float(link["percent"] or 0),
        "target": link["target"] or "bot", "clicks": int(link["clicks"] or 0),
        "orders_count": len(orders_rows), "paid_count": len(paid_rows),
        "revenue_rub": round(sum(float(o["price_rub"] or 0) for o in paid_rows), 2),
        "commission_rub": round(float(acc["s"] or 0) if acc else 0, 2),
        "created_at": link["created_at"] or "",
        "bot_url": "https://t.me/TheVanormousBot?start=ref_" + link["code"],
        "site_url": "https://vanormous.onrender.com/?ref=" + link["code"],
    }


@app.get("/api/admin/ref-links")
def api_admin_ref_links():
    guard = _admin_guard()
    if guard:
        return guard
    db = get_db()
    rows = db.execute("SELECT * FROM ref_links ORDER BY id DESC").fetchall()
    now_ts = time.time()
    out = [_ref_link_payload(db, r, now_ts) for r in rows]
    db.close()
    return jsonify({"ok": True, "links": out})


@app.post("/api/admin/ref-links")
def api_admin_ref_links_create():
    guard = _admin_guard()
    if guard:
        return guard
    data = request.get_json(force=True, silent=True) or {}
    name = str(data.get("name") or "").strip()[:120]
    wallet = str(data.get("wallet") or "").strip()[:300]
    target = "site" if str(data.get("target") or "bot").strip().lower() == "site" else "bot"
    try:
        percent = float(str(data.get("percent") or "0").replace(",", "."))
    except (TypeError, ValueError):
        return jsonify({"ok": False, "error": "Неверный процент"}), 400
    percent = max(0.0, min(percent, 100.0))
    if not wallet:
        return jsonify({"ok": False, "error": "Укажите кошелёк"}), 400
    code = _clean_ref_code(data.get("code")) or secrets.token_hex(4)
    db = get_db()
    if db.execute("SELECT 1 FROM ref_links WHERE code=?", (code,)).fetchone():
        db.close()
        return jsonify({"ok": False, "error": "Такой код уже есть"}), 400
    now = datetime.now().isoformat(timespec="seconds")
    db.execute(
        "INSERT INTO ref_links (code, name, wallet, percent, target, clicks, created_at) VALUES (?,?,?,?,?,?,?)",
        (code, name or "Реф-ссылка", wallet, percent, target, 0, now),
    )
    db.commit()
    row = db.execute("SELECT * FROM ref_links WHERE code=?", (code,)).fetchone()
    payload = _ref_link_payload(db, row, time.time())
    db.close()
    return jsonify({"ok": True, "link": payload})


@app.get("/api/admin/bot-users")
def api_admin_bot_users():
    guard = _admin_guard()
    if guard:
        return guard
    db = get_db()
    rows = db.execute("SELECT * FROM bot_users ORDER BY updated_at DESC LIMIT 500").fetchall()
    now_ts = time.time()
    users = []
    for r in rows:
        until = float(r["search_until"] or 0)
        users.append({
            "tg_user_id": r["tg_user_id"], "chat_id": r["chat_id"], "username": r["username"] or "",
            "first_name": r["first_name"] or "", "ref_code": r["ref_code"] or "",
            "search_until": until, "search_active": until > now_ts,
            "search_remaining": max(0, int(until - now_ts)),
            "updated_at": r["updated_at"] or "", "created_at": r["created_at"] or "",
        })
    db.close()
    return jsonify({"ok": True, "users": users, "now_ts": now_ts})


@app.post("/api/admin/bot-users")
def api_admin_bot_users_update():
    guard = _admin_guard()
    if guard:
        return guard
    data = request.get_json(force=True, silent=True) or {}
    tg_id = re.sub(r"[^0-9]", "", str(data.get("tg_user_id") or ""))[:30]
    if not tg_id:
        return jsonify({"ok": False, "error": "Не указан пользователь"}), 400
    try:
        hours = float(str(data.get("hours") or 2).replace(",", "."))
    except (TypeError, ValueError):
        hours = 2.0
    hours = max(0.0, min(hours, 24 * 30))
    db = get_db()
    row = db.execute("SELECT * FROM bot_users WHERE tg_user_id=?", (tg_id,)).fetchone()
    if not row:
        db.close()
        return jsonify({"ok": False, "error": "Пользователь бота не найден"}), 404
    now_ts = time.time()
    current = float(row["search_until"] or 0)
    base = current if current > now_ts else now_ts
    new_until = base + hours * 3600 if hours > 0 else 0.0
    db.execute("UPDATE bot_users SET search_until=?, updated_at=? WHERE tg_user_id=?",
               (new_until, datetime.now().isoformat(timespec="seconds"), tg_id))
    db.commit()
    db.close()
    return jsonify({"ok": True, "tg_user_id": tg_id, "search_until": new_until,
                    "remaining": max(0, int(new_until - now_ts))})


@app.get("/api/admin/broadcast")
def api_admin_broadcast_info():
    guard = _admin_guard()
    if guard:
        return guard
    db = get_db()
    count = 0
    try:
        row = db.execute("SELECT COUNT(*) AS c FROM mb_users").fetchone()
        count = int(row["c"] or 0) if row else 0
    except Exception:
        count = 0
    db.close()
    return jsonify({"ok": True, "users_count": count, "bot_configured": bool(MARKET_BOT_TOKEN)})


@app.post("/api/admin/broadcast")
def api_admin_broadcast():
    guard = _admin_guard()
    if guard:
        return guard
    data = request.get_json(force=True, silent=True) or {}
    text = str(data.get("text") or "").strip()[:4000]
    photo_url = str(data.get("photo_url") or "").strip()[:1000]
    button_text = str(data.get("button_text") or "").strip()[:60]
    button_url = str(data.get("button_url") or "").strip()[:500]
    if not text:
        return jsonify({"ok": False, "error": "Введите текст рассылки"}), 400
    if not MARKET_BOT_TOKEN:
        return jsonify({"ok": False, "error": "Бот рассылки не настроен"}), 503
    db = get_db()
    try:
        rows = db.execute("SELECT chat_id FROM mb_users WHERE COALESCE(notifications_enabled, 1) = 1").fetchall()
        chat_ids = [str(r["chat_id"]) for r in rows if r["chat_id"]]
    except Exception:
        chat_ids = []
    db.close()
    if not chat_ids:
        return jsonify({"ok": False, "error": "Нет пользователей для рассылки"}), 400
    threading.Thread(target=_broadcast_market, args=(chat_ids, text, photo_url, button_text, button_url), daemon=True).start()
    return jsonify({"ok": True, "queued": len(chat_ids)})


@app.post("/api/cart-sync")
def api_cart_sync():
    data = request.get_json(force=True, silent=True) or {}
    raw_items = data.get("items")
    items = []
    if isinstance(raw_items, list):
        for raw in raw_items[:50]:
            item = _clean_cart_item(raw)
            if item:
                items.append(item)
    if not items:
        return jsonify({"ok": False, "error": "Корзина пуста"}), 400
    code = secrets.token_urlsafe(9)
    now_ts = time.time()
    db = get_db()
    try:
        db.execute("DELETE FROM cart_sync WHERE expires_ts < ?", (now_ts,))
        db.execute(
            "INSERT INTO cart_sync (code, created_at, expires_ts, items_json) VALUES (?,?,?,?)",
            (code, datetime.now().isoformat(timespec="seconds"), now_ts + 24 * 3600,
             json.dumps(items, ensure_ascii=False)),
        )
        db.commit()
    finally:
        db.close()
    return jsonify({"ok": True, "code": code})


@app.get("/api/cart-sync/<code>")
def api_cart_sync_get(code):
    db = get_db()
    row = db.execute("SELECT * FROM cart_sync WHERE code=?", (str(code or "")[:80],)).fetchone()
    if not row or float(row["expires_ts"] or 0) < time.time():
        if row:
            db.execute("DELETE FROM cart_sync WHERE code=?", (str(code or "")[:80],))
            db.commit()
        db.close()
        return jsonify({"ok": False, "error": "Ссылка на корзину устарела"}), 404
    try:
        items = json.loads(row["items_json"] or "[]")
    except Exception:
        items = []
    db.execute("DELETE FROM cart_sync WHERE code=?", (str(code or "")[:80],))
    db.commit()
    db.close()
    return jsonify({"ok": True, "items": items})


@app.post("/api/platega/callback")
@app.post("/webhook/platega")
def platega_callback():
    data = request.get_json(force=True, silent=True)
    # Platega при сохранении Callback URL присылает пустой POST для проверки адреса.
    if not isinstance(data, dict) or not data:
        return jsonify({"ok": True}), 200
    supplied_merchant = (request.headers.get("X-MerchantId") or "").strip()
    supplied_secret = (request.headers.get("X-Secret") or "").strip()
    if (not _platega_configured()
            or not secrets.compare_digest(supplied_merchant, PLATEGA_MERCHANT_ID)
            or not secrets.compare_digest(supplied_secret, PLATEGA_SECRET)):
        return jsonify({"ok": False, "error": "unauthorized"}), 401
    tx_id = str(data.get("id") or "").strip()
    payload_order = str(data.get("payload") or "").strip()
    status = str(data.get("status") or "").strip().upper()
    if not tx_id and not payload_order:
        return jsonify({"ok": False, "error": "bad payload"}), 400
    db = get_db()
    row = None
    if tx_id:
        row = db.execute("SELECT * FROM orders WHERE payment_id=?", (tx_id,)).fetchone()
    if not row and payload_order:
        row = _order_by_public(db, payload_order)
    if not row:
        db.close()
        print("platega callback: order not found", tx_id, payload_order)
        return jsonify({"ok": True}), 200
    note_bits = ["Callback Platega"]
    if data.get("refundId"):
        note_bits.append("refundId=" + str(data.get("refundId")))
    if data.get("refundStatus"):
        note_bits.append("refundStatus=" + str(data.get("refundStatus")))
    if data.get("refundAmount") is not None:
        note_bits.append("refundAmount=" + str(data.get("refundAmount")))
    changed, apply_err = _platega_apply_status(
        db, row, status, amount=data.get("amount"), currency=data.get("currency"),
        tx_id=tx_id, source="Platega", note=" · ".join(note_bits),
    )
    fresh = _order_by_public(db, row["public_id"])
    worker_chat = _worker_chat_id(db, row["worker_id"])
    worker_name = _worker_name(db, row["worker_id"])
    db.close()
    if apply_err:
        _telegram_async_admins(
            "⚠️ Platega: платёж " + tx_id + " не подтверждён для заказа " +
            str(row["public_id"]) + ": " + apply_err
        )
        return jsonify({"ok": True}), 200
    if changed and fresh:
        _notify_confirmed_row(fresh, worker_chat, worker_name)
    return jsonify({"ok": True}), 200


@app.post("/api/order/confirm")
def api_order_confirm():
    return jsonify({
        "ok": False,
        "error": "Подтверждение оплаты выполняется автоматически платёжной системой Platega",
    }), 410


@app.post("/api/bot/register-admin")
def api_bot_register_admin():
    return jsonify({
        "ok": False,
        "error": "Назначение администратора выполняется только через переменные окружения TELEGRAM_ADMIN_CHAT_ID / TELEGRAM_ADMIN_CHAT_IDS",
    }), 403


@app.post("/api/bot/order")
def api_bot_order():
    if PAYMENTS_UNAVAILABLE:
        return jsonify({"ok": False, "error": "Временно недоступно"}), 503
    if not (BOT_API_SECRET or TELEGRAM_BOT_TOKEN):
        return jsonify({"ok": False, "error": "Приём заказов из бота не настроен"}), 503
    supplied = (request.headers.get("X-Bot-Secret") or "").strip()
    if not _bot_secret_ok(supplied):
        return jsonify({"ok": False, "error": "Неавторизованный запрос"}), 401
    bot_bucket = "botorder:" + _client_ip()
    wait = _login_retry_after(bot_bucket, 60, LOGIN_FAIL_WINDOW)
    if wait:
        resp = jsonify({"ok": False, "error": "Слишком много заказов. Попробуйте позже."})
        resp.status_code = 429
        resp.headers["Retry-After"] = str(wait)
        return resp
    _login_record(bot_bucket)
    data = request.get_json(force=True, silent=True) or {}
    name = (data.get("item_name") or "").strip()[:200]
    contact = (data.get("contact") or "").strip()[:200]
    if not name or len(contact) < 2:
        return jsonify({"ok": False, "error": "Укажите товар и контакт"}), 400
    email = (data.get("email") or "").strip()[:254]
    tg_uid = str(data.get("tg_user_id") or "").strip()
    if not email and re.match(r"^\d{5,20}$", tg_uid):
        email = tg_uid + "@telegram.org"
    if email and not _valid_email(email):
        return jsonify({"ok": False, "error": "Укажите корректный e-mail"}), 400
    try:
        price_rub = float(data.get("price_rub") or 0)
    except (TypeError, ValueError):
        price_rub = 0
    if not (price_rub > 0 and price_rub <= 10_000_000):
        return jsonify({"ok": False, "error": "Неверная цена"}), 400
    method_hint = (data.get("method") or "auto").strip()[:60] or "auto"
    comment = (data.get("comment") or "").strip()[:500]
    db = get_db()
    requisite = _pick_requisite(db, method_hint)
    if not requisite:
        db.close()
        return jsonify({"ok": False, "error": "Нет доступных реквизитов для оплаты"}), 503
    payment, requisites_text, pay_message = _payment_from_requisite(requisite, price_rub, 0)
    method = payment.get("method") or "СБП"
    currency = payment.get("currency") or "RUB"
    message = (f"На оплату отведено {PAYMENT_MINUTES} минут. " + pay_message +
               " После поступления оплаты с вами свяжутся по указанному контакту. "
               "Передача подарка занимает некоторое время — пожалуйста, ожидайте.")
    worker_id = _pick_worker(db)
    now = datetime.now().isoformat(timespec="seconds")
    oid = db.insert_id(
        "INSERT INTO orders (created_at, slug, item_name, model, serial, base_ton, price_ton, price_usd, price_rub, currency, contact, email, method, comment, status, worker_id, base_rub, profit_rub, worker_fee_rub, updated_at, source, requisite_id, requisites_text)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (now, "telegram-bot", name, "", "", 0, 0, 0, price_rub, currency, contact, email, method,
         comment, STATUS_NEW, worker_id, 0.0, price_rub, 0.0, now, "bot",
         requisite.get("id") or "", requisites_text),
    )
    public_id = _new_public_id(db)
    confirm_token = secrets.token_urlsafe(32)
    db.execute("UPDATE orders SET public_id=?, confirm_token=? WHERE id=?", (public_id, confirm_token, oid))
    _log_event(db, oid, "Telegram-бот", "created", "", STATUS_NEW, "Заказ из Telegram-бота")
    db.commit()
    worker_chat = _worker_chat_id(db, worker_id)
    worker_name = _worker_name(db, worker_id)
    db.close()
    _notify_new_order({
        "public_id": public_id, "item_name": name, "model": "", "serial": "",
        "price_rub": price_rub, "price_ton": 0, "method": method, "currency": currency,
        "contact": contact, "email": email, "comment": comment, "created_at": now,
        "requisites_text": requisites_text,
    }, worker_chat, worker_name)
    return jsonify({
        "ok": True, "order_id": public_id, "confirm_token": confirm_token, "price_rub": price_rub,
        "status": STATUS_NEW, "method": method, "currency": currency,
        "requisites_text": requisites_text, "payment": payment,
        "message": message, "payment_minutes": PAYMENT_MINUTES,
    })


@app.get("/api/orders")
def api_orders():
    g = _admin_guard()
    if g:
        return g
    db = get_db()
    rows = db.execute("SELECT * FROM orders ORDER BY id DESC LIMIT 50").fetchall()
    db.close()
    out = []
    for r in rows:
        d = dict(r)
        d.pop("confirm_token", None)
        out.append(d)
    return jsonify({"ok": True, "orders": out})


# ================== АДМИН-ПАНЕЛЬ ==================

@app.post("/api/admin/login")
def api_admin_login():
    ip = _client_ip()
    bucket = "admin:" + ip
    wait = _login_retry_after(bucket, LOGIN_FAIL_LIMIT, LOGIN_FAIL_WINDOW)
    if wait:
        resp = jsonify({"ok": False, "error": "Слишком много попыток входа. Попробуйте через " + str(wait) + " с."})
        resp.status_code = 429
        resp.headers["Retry-After"] = str(wait)
        return resp
    data = request.get_json(force=True, silent=True) or {}
    pw = (data.get("password") or "").strip()
    if not _admin_password_configured():
        return jsonify({"ok": False, "error": "Вход администратора не настроен: задайте ADMIN_PASSWORD на сервере"}), 503
    if not _admin_password_ok(pw):
        _login_record(bucket)
        _admin_audit("login_failed", "Неверный пароль", ip)
        return jsonify({"ok": False, "error": "Неверный пароль"}), 401
    if not _telegram_token() or not _telegram_admin_chats():
        _admin_audit("2fa_unavailable", "Telegram не настроен", ip)
        return jsonify({"ok": False, "error": "Двухфакторная проверка недоступна: Telegram-бот не настроен"}), 503
    code = f"{secrets.randbelow(1000000):06d}"
    challenge = secrets.token_urlsafe(32)
    salt = secrets.token_hex(16)
    now_ts = time.time()
    db = get_db()
    db.execute("DELETE FROM admin_login_challenges WHERE expires_ts <= ?", (now_ts,))
    db.execute(
        "INSERT INTO admin_login_challenges (challenge, salt, digest, expires_ts, attempts, ip, created_at) "
        "VALUES (?,?,?,?,?,?,?)",
        (
            challenge, salt, _admin_code_digest(salt, code), now_ts + ADMIN_2FA_TTL, 0, ip,
            datetime.now().isoformat(timespec="seconds"),
        ),
    )
    db.commit()
    db.close()
    if not _admin_2fa_send_code(code, ip):
        db = get_db()
        db.execute("DELETE FROM admin_login_challenges WHERE challenge=?", (challenge,))
        db.commit()
        db.close()
        _admin_audit("2fa_send_failed", "Не удалось отправить код", ip)
        return jsonify({"ok": False, "error": "Не удалось отправить код в Telegram. Попробуйте позже."}), 503
    _admin_audit("2fa_code_sent", "Код отправлен в Telegram", ip)
    return jsonify({"ok": True, "twofa_required": True, "challenge": challenge, "expires_in": ADMIN_2FA_TTL})


@app.post("/api/admin/login/verify")
def api_admin_login_verify():
    ip = _client_ip()
    bucket = "admin:" + ip
    wait = _login_retry_after(bucket, LOGIN_FAIL_LIMIT, LOGIN_FAIL_WINDOW)
    if wait:
        resp = jsonify({"ok": False, "error": "Слишком много попыток входа. Попробуйте через " + str(wait) + " с."})
        resp.status_code = 429
        resp.headers["Retry-After"] = str(wait)
        return resp
    data = request.get_json(force=True, silent=True) or {}
    challenge = str(data.get("challenge") or "").strip()
    code = str(data.get("code") or "").strip()
    if not challenge or not re.match(r"^\d{6}$", code):
        _login_record(bucket)
        _admin_audit("2fa_failed", "Неверный формат кода", ip)
        return jsonify({"ok": False, "error": "Введите 6-значный код из Telegram"}), 401
    now_ts = time.time()
    ok = False
    reason = "bad"
    db = get_db()
    row = db.execute("SELECT * FROM admin_login_challenges WHERE challenge=?", (challenge,)).fetchone()
    if not row:
        reason = "expired"
    elif float(row["expires_ts"] or 0) <= now_ts:
        db.execute("DELETE FROM admin_login_challenges WHERE challenge=?", (challenge,))
        db.commit()
        reason = "expired"
    elif int(row["attempts"] or 0) >= ADMIN_2FA_MAX_ATTEMPTS:
        db.execute("DELETE FROM admin_login_challenges WHERE challenge=?", (challenge,))
        db.commit()
        reason = "expired"
    else:
        supplied_digest = _admin_code_digest(row["salt"], code)
        if secrets.compare_digest(str(row["digest"] or ""), supplied_digest):
            db.execute("DELETE FROM admin_login_challenges WHERE challenge=?", (challenge,))
            db.commit()
            ok = True
        else:
            attempts = int(row["attempts"] or 0) + 1
            if attempts >= ADMIN_2FA_MAX_ATTEMPTS:
                db.execute("DELETE FROM admin_login_challenges WHERE challenge=?", (challenge,))
                db.commit()
                reason = "expired"
            else:
                db.execute("UPDATE admin_login_challenges SET attempts=? WHERE challenge=?", (attempts, challenge))
                db.commit()
                reason = "bad"
    db.close()
    if not ok:
        _login_record(bucket)
        if reason == "expired":
            msg = "Код истёк или попытки исчерпаны. Войдите заново."
        else:
            msg = "Неверный код. Попробуйте ещё раз."
        _admin_audit("2fa_failed", msg, ip)
        return jsonify({"ok": False, "error": msg}), 401
    token, csrf, expires_at = _admin_create_session()
    _login_clear(bucket)
    _admin_audit("login_success", "Вход в админ-панель", ip)
    _admin_notify_login(ip)
    resp = jsonify({"ok": True, "expires_at": expires_at})
    _set_admin_cookies(resp, token, csrf)
    return resp


@app.post("/api/admin/logout")
def api_admin_logout():
    session = _admin_session()
    if session:
        supplied = (request.headers.get("X-CSRF-Token") or "").strip()
        stored = str(session["csrf_token"] or "")
        if not supplied or not stored or not secrets.compare_digest(supplied, stored):
            _admin_audit("csrf_failed", request.path)
            return jsonify({"ok": False, "error": "Неверный CSRF-токен. Обновите страницу."}), 403
        db = get_db()
        db.execute("DELETE FROM admin_sessions WHERE token=?", (session["token"],))
        db.commit()
        db.close()
        _admin_audit("logout", "Выход из админ-панели")
    resp = jsonify({"ok": True})
    _clear_admin_cookies(resp)
    return resp


@app.post("/api/admin/logout-all")
def api_admin_logout_all():
    g = _admin_guard()
    if g:
        return g
    db = get_db()
    db.execute("DELETE FROM admin_sessions")
    db.commit()
    db.close()
    _admin_audit("logout_all", "Выход на всех устройствах")
    resp = jsonify({"ok": True})
    _clear_admin_cookies(resp)
    return resp


@app.get("/api/admin/overview")
def api_admin_overview():
    g = _admin_guard()
    if g:
        return g
    db = get_db()
    orders = db.execute("SELECT * FROM orders ORDER BY id DESC").fetchall()
    workers = db.execute("SELECT * FROM workers").fetchall()
    recent_rows = db.execute(
        "SELECT o.*, w.name AS worker_name FROM orders o LEFT JOIN workers w ON w.id=o.worker_id "
        "ORDER BY o.id DESC LIMIT 8"
    ).fetchall()
    db.close()
    counts = {STATUS_NEW: 0, STATUS_PAID: 0, STATUS_WORK: 0, STATUS_DONE: 0, STATUS_REJECT: 0}
    revenue_done = profit_done = worker_fee_done = revenue_all = 0.0
    active_assigned = 0
    for o in orders:
        st = o["status"] or STATUS_NEW
        counts[st] = counts.get(st, 0) + 1
        if st == STATUS_DONE:
            revenue_done += float(o["price_rub"] or 0)
            profit_done += float(o["profit_rub"] or 0)
            worker_fee_done += float(o["worker_fee_rub"] or 0)
        if st != STATUS_REJECT:
            revenue_all += float(o["price_rub"] or 0)
        if st in ACTIVE_STATUSES and o["worker_id"]:
            active_assigned += 1
    days = {}
    for i in range(13, -1, -1):
        d = (_msk_now() - timedelta(days=i)).strftime("%Y-%m-%d")
        days[d] = {"date": d, "orders": 0, "done": 0, "revenue": 0.0, "profit": 0.0}
    for o in orders:
        day = _msk_date(o["created_at"])
        if day in days:
            days[day]["orders"] += 1
            if o["status"] == STATUS_DONE:
                days[day]["done"] += 1
                days[day]["revenue"] += float(o["price_rub"] or 0)
                days[day]["profit"] += float(o["profit_rub"] or 0)
    top = {}
    for o in orders:
        key = o["item_name"] or "—"
        t = top.setdefault(key, {"item_name": key, "count": 0, "revenue": 0.0})
        t["count"] += 1
        if o["status"] == STATUS_DONE:
            t["revenue"] += float(o["price_rub"] or 0)
    top_list = sorted(top.values(), key=lambda x: (-x["count"], -x["revenue"]))[:5]
    non_rejected = sum(v for k, v in counts.items() if k != STATUS_REJECT)
    return jsonify({
        "ok": True,
        "counts": {"total": len(orders), "new": counts.get(STATUS_NEW, 0), "paid": counts.get(STATUS_PAID, 0),
                   "work": counts.get(STATUS_WORK, 0), "done": counts.get(STATUS_DONE, 0),
                   "rejected": counts.get(STATUS_REJECT, 0)},
        "money": {"balance_usd": 12458, "revenue_done": round(revenue_done, 2), "revenue_all": round(revenue_all, 2),
                  "profit_done": round(profit_done, 2), "worker_fee_done": round(worker_fee_done, 2),
                  "net_done": round(profit_done - worker_fee_done, 2),
                  "avg_check": round(revenue_all / max(1, non_rejected), 2)},
        "workers": {"total": len(workers), "active": sum(1 for w in workers if w["active"]),
                    "active_assigned": active_assigned},
        "daily": list(days.values()),
        "top": top_list,
        "recent": [_order_json(r) for r in recent_rows],
        "rates": rates(),
    })


@app.get("/api/admin/notifications")
def api_admin_notifications():
    g = _admin_guard()
    if g:
        return g
    try:
        after = int(request.args.get("after") or 0)
    except (TypeError, ValueError):
        after = 0
    latest = (request.args.get("latest") or "") == "1"
    db = get_db()
    if latest:
        rows = db.execute(
            "SELECT id, created_at, kind, order_public_id, text FROM admin_notifications ORDER BY id DESC LIMIT 50"
        ).fetchall()
    else:
        rows = db.execute(
            "SELECT id, created_at, kind, order_public_id, text FROM admin_notifications "
            "WHERE id>? ORDER BY id ASC LIMIT 50", (after,),
        ).fetchall()
    max_row = db.execute("SELECT COALESCE(MAX(id),0) AS m FROM admin_notifications").fetchone()
    db.close()
    try:
        max_id = int(max_row["m"] or 0) if max_row else 0
    except Exception:
        max_id = 0
    items = [{
        "id": r["id"],
        "created_at": r["created_at"] or "",
        "created_ts": _parse_ts(r["created_at"]),
        "kind": r["kind"] or "",
        "order_public_id": r["order_public_id"] or "",
        "text": r["text"] or "",
    } for r in rows]
    return jsonify({"ok": True, "items": items, "max_id": max_id})


@app.get("/api/admin/orders")
def api_admin_orders():
    g = _admin_guard()
    if g:
        return g
    status = (request.args.get("status") or "").strip()
    worker_id = (request.args.get("worker_id") or "").strip()
    q = (request.args.get("q") or "").strip().lower()
    db = get_db()
    sql = "SELECT o.*, w.name AS worker_name FROM orders o LEFT JOIN workers w ON w.id=o.worker_id WHERE 1=1"
    params = []
    if status == "active":
        sql += " AND o.status IN (?,?,?)"
        params += list(ACTIVE_STATUSES)
    elif status:
        sql += " AND o.status=?"
        params.append(status)
    if worker_id:
        if worker_id == "none":
            sql += " AND o.worker_id IS NULL"
        else:
            sql += " AND o.worker_id=?"
            params.append(int(worker_id) if worker_id.isdigit() else -1)
    sql += " ORDER BY o.id DESC LIMIT 400"
    rows = db.execute(sql, params).fetchall()
    db.close()
    items = [_order_json(r) for r in rows]
    if q:
        items = [x for x in items if q in (
            str(x.get("public_id") or "") + " " + str(x.get("item_name") or "") + " " +
            str(x.get("model") or "") + " " + str(x.get("contact") or "") + " " + str(x.get("serial") or "")
        ).lower()]
    return jsonify({"ok": True, "orders": items, "total": len(items)})


@app.post("/api/admin/order/update")
def api_admin_order_update():
    g = _admin_guard()
    if g:
        return g
    data = request.get_json(force=True, silent=True) or {}
    order_id = str(data.get("order_id") or "").strip()
    action = (data.get("action") or "").strip()
    note = (data.get("note") or "").strip()
    if not order_id or not action:
        return jsonify({"ok": False, "error": "Не указан заказ или действие"}), 400
    db = get_db()
    order = _order_by_public(db, order_id)
    if not order:
        db.close()
        return jsonify({"ok": False, "error": "Заказ не найден"}), 404
    actor = "Администратор"
    if action == "assign":
        wid = data.get("worker_id")
        wid = int(wid) if str(wid or "").isdigit() else None
        if wid:
            w = db.execute("SELECT id FROM workers WHERE id=?", (wid,)).fetchone()
            if not w:
                db.close()
                return jsonify({"ok": False, "error": "Работник не найден"}), 404
        now = datetime.now().isoformat(timespec="seconds")
        db.execute("UPDATE orders SET worker_id=?, updated_at=? WHERE id=?", (wid, now, order["id"]))
        _log_event(db, order["id"], actor, "assign", order["status"], order["status"],
                   "Назначен работник ID " + str(wid) if wid else "Работник снят")
        db.commit()
        row = db.execute("SELECT o.*, w.name AS worker_name FROM orders o LEFT JOIN workers w ON w.id=o.worker_id WHERE o.id=?",
                         (order["id"],)).fetchone()
        worker_chat = _worker_chat_id(db, wid) if wid else None
        worker_name = _worker_name(db, wid) if wid else ""
        order_data = _order_json(row) if row else None
        db.close()
        if wid and order_data:
            _notify_new_order(
                order_data, worker_chat, worker_name,
                dedupe_key="order_assigned:" + str(order["public_id"]) + ":" + str(wid) + ":" + str(int(time.time())),
            )
        return jsonify({"ok": True, "order": _order_json(row)})
    mapping = {"confirm_payment": STATUS_PAID, "start": STATUS_WORK, "done": STATUS_DONE,
               "reject": STATUS_REJECT, "reopen": STATUS_WORK}
    new_status = mapping.get(action)
    if not new_status:
        db.close()
        return jsonify({"ok": False, "error": "Неизвестное действие"}), 400
    if order["status"] in (STATUS_DONE, STATUS_REJECT) and action not in ("reopen",):
        db.close()
        return jsonify({"ok": False, "error": "Заказ уже завершён"}), 400
    if action == "confirm_payment" and order["status"] not in (STATUS_NEW, STATUS_PAID):
        db.close()
        return jsonify({"ok": False, "error": "Подтвердить оплату можно только для нового заказа"}), 400
    _apply_status(db, order, new_status, actor, note)
    if action == "confirm_payment":
        _accrue_ref_commission(db, order)
    db.commit()
    row = db.execute("SELECT o.*, w.name AS worker_name FROM orders o LEFT JOIN workers w ON w.id=o.worker_id WHERE o.id=?",
                     (order["id"],)).fetchone()
    db.close()
    return jsonify({"ok": True, "order": _order_json(row)})


@app.get("/api/admin/workers")
def api_admin_workers():
    g = _admin_guard()
    if g:
        return g
    db = get_db()
    workers = db.execute("SELECT * FROM workers ORDER BY id DESC").fetchall()
    out = []
    for w in workers:
        rows = db.execute("SELECT status, price_rub, worker_fee_rub FROM orders WHERE worker_id=?", (w["id"],)).fetchall()
        active = sum(1 for r in rows if r["status"] in ACTIVE_STATUSES)
        done = [r for r in rows if r["status"] == STATUS_DONE]
        out.append({
            "id": w["id"], "name": w["name"], "token": w["token"], "share_pct": w["share_pct"],
            "active": bool(w["active"]), "created_at": w["created_at"],
            "created_ts": _parse_ts(w["created_at"]),
            "token_expires_at": (w["token_expires_at"] if "token_expires_at" in w.keys() else "") or "",
            "telegram_chat_id": (w["telegram_chat_id"] if "telegram_chat_id" in w.keys() else "") or "",
            "orders_total": len(rows), "active_count": active, "done_count": len(done),
            "revenue_done": round(sum(float(r["price_rub"] or 0) for r in done), 2),
            "earned": round(sum(float(r["worker_fee_rub"] or 0) for r in done), 2),
        })
    db.close()
    return jsonify({"ok": True, "workers": out})


@app.post("/api/admin/workers/create")
def api_admin_worker_create():
    g = _admin_guard()
    if g:
        return g
    data = request.get_json(force=True, silent=True) or {}
    name = (data.get("name") or "").strip()[:80]
    if not name:
        return jsonify({"ok": False, "error": "Укажите имя работника"}), 400
    default_share = get_setting("worker_default_share", DEFAULT_WORKER_SHARE)
    try:
        share = float(data.get("share_pct") if data.get("share_pct") not in (None, "") else default_share)
    except (TypeError, ValueError):
        share = float(default_share)
    share = max(0.0, min(100.0, share))
    token = "VN-" + secrets.token_hex(16).upper()
    now = datetime.now()
    expires_at = (now + timedelta(days=WORKER_TOKEN_DAYS)).isoformat(timespec="seconds")
    db = get_db()
    wid = db.insert_id("INSERT INTO workers (name, token, share_pct, active, created_at, token_expires_at) VALUES (?,?,?,?,?,?)",
                       (name, token, share, 1, now.isoformat(timespec="seconds"), expires_at))
    db.commit()
    w = db.execute("SELECT * FROM workers WHERE id=?", (wid,)).fetchone()
    db.close()
    return jsonify({"ok": True, "worker": {"id": w["id"], "name": w["name"], "token": w["token"],
                                           "share_pct": w["share_pct"], "active": True,
                                           "token_expires_at": w["token_expires_at"]}})


@app.post("/api/admin/workers/update")
def api_admin_worker_update():
    g = _admin_guard()
    if g:
        return g
    data = request.get_json(force=True, silent=True) or {}
    wid = data.get("id")
    if not str(wid or "").isdigit():
        return jsonify({"ok": False, "error": "Не указан работник"}), 400
    db = get_db()
    w = db.execute("SELECT * FROM workers WHERE id=?", (int(wid),)).fetchone()
    if not w:
        db.close()
        return jsonify({"ok": False, "error": "Работник не найден"}), 404
    name = (data.get("name") or w["name"]).strip()[:80] or w["name"]
    share = w["share_pct"]
    if data.get("share_pct") not in (None, ""):
        try:
            share = max(0.0, min(100.0, float(data.get("share_pct"))))
        except (TypeError, ValueError):
            pass
    active = w["active"]
    if data.get("active") is not None:
        active = 1 if data.get("active") else 0
    token = w["token"]
    expires_at = (w["token_expires_at"] if "token_expires_at" in w.keys() else "") or ""
    if data.get("regenerate_token"):
        token = "VN-" + secrets.token_hex(16).upper()
        expires_at = (datetime.now() + timedelta(days=WORKER_TOKEN_DAYS)).isoformat(timespec="seconds")
    tg_chat = (w["telegram_chat_id"] if "telegram_chat_id" in w.keys() else "") or ""
    if "telegram_chat_id" in data:
        tg_chat = str(data.get("telegram_chat_id") or "").strip()
    db.execute("UPDATE workers SET name=?, share_pct=?, active=?, token=?, telegram_chat_id=?, token_expires_at=? WHERE id=?",
               (name, share, active, token, tg_chat, expires_at, w["id"]))
    db.commit()
    nw = db.execute("SELECT * FROM workers WHERE id=?", (w["id"],)).fetchone()
    db.close()
    return jsonify({"ok": True, "worker": {"id": nw["id"], "name": nw["name"], "token": nw["token"],
                                           "share_pct": nw["share_pct"], "active": bool(nw["active"]),
                                           "token_expires_at": (nw["token_expires_at"] if "token_expires_at" in nw.keys() else "") or "",
                                           "telegram_chat_id": (nw["telegram_chat_id"] if "telegram_chat_id" in nw.keys() else "") or ""}})


@app.get("/api/admin/finance")
def api_admin_finance():
    g = _admin_guard()
    if g:
        return g
    db = get_db()
    orders = db.execute("SELECT * FROM orders").fetchall()
    workers = db.execute("SELECT * FROM workers").fetchall()
    db.close()
    done = [o for o in orders if o["status"] == STATUS_DONE]
    revenue = sum(float(o["price_rub"] or 0) for o in done)
    cost = sum(float(o["base_rub"] or 0) for o in done)
    profit = sum(float(o["profit_rub"] or 0) for o in done)
    fees = sum(float(o["worker_fee_rub"] or 0) for o in done)
    by_worker = []
    for w in workers:
        wd = [o for o in done if o["worker_id"] == w["id"]]
        by_worker.append({
            "id": w["id"], "name": w["name"], "share_pct": w["share_pct"], "done": len(wd),
            "revenue": round(sum(float(o["price_rub"] or 0) for o in wd), 2),
            "profit": round(sum(float(o["profit_rub"] or 0) for o in wd), 2),
            "earned": round(sum(float(o["worker_fee_rub"] or 0) for o in wd), 2),
        })
    days = []
    for i in range(13, -1, -1):
        d = (_msk_now() - timedelta(days=i)).strftime("%Y-%m-%d")
        dd = [o for o in done if _msk_date(o["completed_at"]) == d]
        days.append({
            "date": d, "done": len(dd),
            "revenue": round(sum(float(o["price_rub"] or 0) for o in dd), 2),
            "profit": round(sum(float(o["profit_rub"] or 0) for o in dd), 2),
            "earned": round(sum(float(o["worker_fee_rub"] or 0) for o in dd), 2),
        })
    return jsonify({"ok": True,
                    "totals": {"revenue": round(revenue, 2), "cost": round(cost, 2), "profit": round(profit, 2),
                               "worker_fees": round(fees, 2), "net": round(profit - fees, 2), "done_count": len(done)},
                    "by_worker": by_worker, "daily": days})


@app.get("/api/admin/settings")
def api_admin_settings_get():
    g = _admin_guard()
    if g:
        return g
    security_log = []
    try:
        db = get_db()
        rows = db.execute(
            "SELECT at, ip, event, detail FROM admin_security_log ORDER BY id DESC LIMIT 20"
        ).fetchall()
        db.close()
        security_log = [
            {"at": r["at"], "ip": r["ip"], "event": r["event"], "detail": r["detail"]}
            for r in rows
        ]
    except Exception:
        security_log = []
    return jsonify({
        "ok": True,
        "fees": {"shop": SHOP_FEE_PCT, "trader": TRADER_FEE_PCT, "withdraw": WITHDRAW_FEE_PCT, "fixed_ton": FIXED_FEE_TON},
        "worker_default_share": float(get_setting("worker_default_share", DEFAULT_WORKER_SHARE)),
        "premium_plans_text": get_setting("premium_plans_text", DEFAULT_PREMIUM_TEXT),
        "star_packages_text": get_setting("star_packages_text", DEFAULT_STARS_TEXT),
        "requisites": {"sbp_phone": SBP_PHONE, "sbp_bank": SBP_BANK,
                       "sbp_recipient": SBP_RECIPIENT, "ton_wallet": TON_WALLET},
        "admin_password_env": bool(os.environ.get("ADMIN_PASSWORD")),
        "admin_session_hours": ADMIN_SESSION_HOURS,
        "notify": {
            "email_configured": _email_configured(),
            "email_provider": _email_provider(),
            "email_to": ORDER_EMAIL_TO if _email_configured() else "",
            "email_from": EMAIL_FROM if _email_configured() else "",
            "telegram_configured": bool(TELEGRAM_BOT_TOKEN),
            "telegram_admin_linked": bool(_telegram_admin_chats()),
        },
        "security_log": security_log,
    })


@app.post("/api/admin/settings")
def api_admin_settings_post():
    g = _admin_guard()
    if g:
        return g
    data = request.get_json(force=True, silent=True) or {}
    if data.get("worker_default_share") not in (None, ""):
        try:
            v = max(0.0, min(100.0, float(data.get("worker_default_share"))))
        except (TypeError, ValueError):
            return jsonify({"ok": False, "error": "Неверное значение доли"}), 400
        set_setting("worker_default_share", v)
    if "premium_plans_text" in data:
        set_setting("premium_plans_text", str(data.get("premium_plans_text") or "")[:3000])
    if "star_packages_text" in data:
        set_setting("star_packages_text", str(data.get("star_packages_text") or "")[:3000])
    pw = (data.get("new_password") or "").strip()
    if pw:
        if len(pw) < 10:
            return jsonify({"ok": False, "error": "Пароль слишком короткий (минимум 10 символов)"}), 400
        if os.environ.get("ADMIN_PASSWORD"):
            return jsonify({"ok": False, "error": "Пароль задан через переменную окружения ADMIN_PASSWORD"}), 400
        cur = (data.get("current_password") or "").strip()
        if not _admin_password_ok(cur):
            _login_record("admin:" + _client_ip())
            return jsonify({"ok": False, "error": "Неверный текущий пароль"}), 400
        set_setting("admin_password_hash", _hash_pw(pw))
        db = get_db()
        db.execute("DELETE FROM admin_sessions")
        db.commit()
        db.close()
        return jsonify({"ok": True, "re_auth": True, "message": "Пароль изменён. Войдите заново."})
    return jsonify({"ok": True})


# ================== КАБИНЕТ РАБОТНИКА ==================

@app.post("/api/worker/login")
def api_worker_login():
    bucket = "worker:" + _client_ip()
    wait = _login_retry_after(bucket, WORKER_LOGIN_FAIL_LIMIT, LOGIN_FAIL_WINDOW)
    if wait:
        resp = jsonify({"ok": False, "error": "Слишком много попыток входа. Попробуйте через " + str(wait) + " с."})
        resp.status_code = 429
        resp.headers["Retry-After"] = str(wait)
        return resp
    data = request.get_json(force=True, silent=True) or {}
    token = (data.get("token") or "").strip()
    db = get_db()
    w = db.execute("SELECT * FROM workers WHERE token=?", (token,)).fetchone()
    db.close()
    if not w or not w["active"] or _worker_token_expired(w):
        _login_record(bucket)
        return jsonify({"ok": False, "error": "Токен не найден, отключён или истёк"}), 401
    _login_clear(bucket)
    return jsonify({"ok": True, "worker": _worker_public(w)})


@app.get("/api/worker/me")
def api_worker_me():
    g = _worker_guard()
    if g:
        return g
    w = _worker_check()
    db = get_db()
    rows = db.execute("SELECT * FROM orders WHERE worker_id=?", (w["id"],)).fetchall()
    db.close()
    done = [o for o in rows if o["status"] == STATUS_DONE]
    active = [o for o in rows if o["status"] in ACTIVE_STATUSES]
    now = _msk_now()
    month = now.strftime("%Y-%m")
    today = now.strftime("%Y-%m-%d")
    earned = sum(float(o["worker_fee_rub"] or 0) for o in done)
    return jsonify({
        "ok": True, "worker": _worker_public(w),
        "stats": {
            "active_count": len(active), "done_count": len(done),
            "done_month": sum(1 for o in done if _msk_date(o["completed_at"])[:7] == month),
            "earned_total": round(earned, 2),
            "earned_month": round(sum(float(o["worker_fee_rub"] or 0) for o in done
                                      if _msk_date(o["completed_at"])[:7] == month), 2),
            "earned_today": round(sum(float(o["worker_fee_rub"] or 0) for o in done
                                      if _msk_date(o["completed_at"]) == today), 2),
            "avg_fee": round(earned / len(done), 2) if done else 0,
            "new_count": sum(1 for o in rows if o["status"] in (STATUS_NEW, STATUS_PAID)),
            "work_count": sum(1 for o in rows if o["status"] == STATUS_WORK),
        },
    })


@app.get("/api/worker/orders")
def api_worker_orders():
    g = _worker_guard()
    if g:
        return g
    w = _worker_check()
    tab = (request.args.get("tab") or "new").strip()
    q = (request.args.get("q") or "").strip().lower()
    db = get_db()
    rows = db.execute("SELECT * FROM orders WHERE worker_id=? ORDER BY id DESC LIMIT 400", (w["id"],)).fetchall()
    db.close()
    items = [_order_json(r) for r in rows]
    if tab == "new":
        items = [x for x in items if x["status"] in (STATUS_NEW, STATUS_PAID)]
    elif tab == "work":
        items = [x for x in items if x["status"] == STATUS_WORK]
    elif tab == "done":
        items = [x for x in items if x["status"] == STATUS_DONE]
    elif tab == "rejected":
        items = [x for x in items if x["status"] == STATUS_REJECT]
    if q:
        items = [x for x in items if q in (
            str(x.get("public_id") or "") + " " + str(x.get("item_name") or "") + " " +
            str(x.get("model") or "") + " " + str(x.get("contact") or "") + " " + str(x.get("serial") or "")
        ).lower()]
    return jsonify({"ok": True, "orders": items, "total": len(items)})


@app.post("/api/worker/order/update")
def api_worker_order_update():
    g = _worker_guard()
    if g:
        return g
    w = _worker_check()
    data = request.get_json(force=True, silent=True) or {}
    order_id = str(data.get("order_id") or "").strip()
    action = (data.get("action") or "").strip()
    note = (data.get("note") or "").strip()
    if not order_id or action not in ("accept", "complete", "reject"):
        return jsonify({"ok": False, "error": "Неверные данные"}), 400
    db = get_db()
    order = _order_by_public(db, order_id)
    if not order:
        db.close()
        return jsonify({"ok": False, "error": "Заказ не найден"}), 404
    if order["worker_id"] != w["id"]:
        db.close()
        return jsonify({"ok": False, "error": "Заказ назначен другому работнику"}), 403
    actor = "Работник: " + w["name"]
    if action == "accept":
        if order["status"] not in (STATUS_NEW, STATUS_PAID):
            db.close()
            return jsonify({"ok": False, "error": "Заказ уже взят в работу или завершён"}), 400
        _apply_status(db, order, STATUS_WORK, actor, note)
    elif action == "complete":
        if order["status"] != STATUS_WORK:
            db.close()
            return jsonify({"ok": False, "error": "Сначала возьмите заказ в работу"}), 400
        _apply_status(db, order, STATUS_DONE, actor, note)
    elif action == "reject":
        if order["status"] not in (STATUS_NEW, STATUS_PAID, STATUS_WORK):
            db.close()
            return jsonify({"ok": False, "error": "Заказ уже завершён"}), 400
        if not note:
            db.close()
            return jsonify({"ok": False, "error": "Укажите причину отклонения"}), 400
        _apply_status(db, order, STATUS_REJECT, actor, note)
    db.commit()
    row = db.execute("SELECT * FROM orders WHERE id=?", (order["id"],)).fetchone()
    db.close()
    try:
        _notify_worker_status({
            "public_id": row["public_id"], "item_name": row["item_name"], "model": row["model"],
            "serial": row["serial"], "price_rub": row["price_rub"], "price_ton": row["price_ton"],
            "method": row["method"], "currency": row["currency"], "contact": row["contact"],
            "requisites_text": (row["requisites_text"] if "requisites_text" in row.keys() else "") or "",
            "comment": row["comment"], "created_at": row["created_at"],
        }, action, w["name"], note)
    except Exception:
        pass
    return jsonify({"ok": True, "order": _order_json(row)})


@app.get("/api/worker/stats")
def api_worker_stats():
    g = _worker_guard()
    if g:
        return g
    w = _worker_check()
    db = get_db()
    rows = db.execute("SELECT * FROM orders WHERE worker_id=? AND status=? ORDER BY completed_at DESC",
                      (w["id"], STATUS_DONE)).fetchall()
    db.close()
    now = _msk_now()
    month = now.strftime("%Y-%m")
    today = now.strftime("%Y-%m-%d")
    earned_total = sum(float(o["worker_fee_rub"] or 0) for o in rows)
    days = []
    for i in range(13, -1, -1):
        d = (now - timedelta(days=i)).strftime("%Y-%m-%d")
        dd = [o for o in rows if _msk_date(o["completed_at"]) == d]
        days.append({
            "date": d, "done": len(dd),
            "earned": round(sum(float(o["worker_fee_rub"] or 0) for o in dd), 2),
            "revenue": round(sum(float(o["price_rub"] or 0) for o in dd), 2),
        })
    return jsonify({
        "ok": True, "share_pct": w["share_pct"],
        "totals": {
            "earned_total": round(earned_total, 2),
            "earned_month": round(sum(float(o["worker_fee_rub"] or 0) for o in rows
                                      if _msk_date(o["completed_at"])[:7] == month), 2),
            "earned_today": round(sum(float(o["worker_fee_rub"] or 0) for o in rows
                                      if _msk_date(o["completed_at"]) == today), 2),
            "done_count": len(rows),
            "done_month": sum(1 for o in rows if _msk_date(o["completed_at"])[:7] == month),
            "avg_fee": round(earned_total / len(rows), 2) if rows else 0,
            "revenue_total": round(sum(float(o["price_rub"] or 0) for o in rows), 2),
        },
        "daily": days,
    })


@app.get("/api/health")
def api_health():
    db_ok = True
    db_state = "ok"
    try:
        db = get_db()
        db.execute("SELECT 1").fetchone()
        db.close()
    except Exception as exc:
        db_ok = False
        db_state = str(exc)[:120]
    payload = {
        "ok": db_ok,
        "status": "ok" if db_ok else "error",
        "db": "postgres" if USE_PG else "sqlite",
        "db_state": db_state,
        "payments_configured": bool(_platega_configured()),
        "email_configured": bool(_email_configured()),
        "telegram_configured": bool(_telegram_token()),
        "requests_bot_configured": bool(REQUESTS_BOT_TOKEN),
        "requests_bot_polling": bool(_rb_poll_state.get("running")),
        "requests_bot": {
            "configured": bool(REQUESTS_BOT_TOKEN),
            "polling": bool(_rb_poll_state.get("running")),
            "token_valid": _rb_poll_state.get("token_valid"),
            "username": _rb_poll_state.get("username") or "",
            "last_error": _rb_poll_state.get("last_error") or "",
            "last_handler_error": _rb_poll_state.get("last_handler_error") or "",
            "webhook_was_set": _rb_poll_state.get("webhook_was_set"),
            "webhook_deleted": _rb_poll_state.get("webhook_deleted"),
            "last_poll_age_sec": (int(time.time() - _rb_poll_state["last_poll_at"])
                                  if _rb_poll_state.get("last_poll_at") else None),
            "last_ok_age_sec": (int(time.time() - _rb_poll_state["last_ok_at"])
                                if _rb_poll_state.get("last_ok_at") else None),
        },
        "receipt_bot": {
            "configured": bool(RECEIPT_BOT_TOKEN),
            "running": bool(_receipt_bot_state.get("running")),
            "stage": _receipt_bot_state.get("stage") or "",
            "username": _receipt_bot_state.get("username") or "",
            "last_error": _receipt_bot_state.get("last_error") or "",
            "age_sec": (int(time.time() - _receipt_bot_state["started_at"])
                        if _receipt_bot_state.get("started_at") else None),
        },
        "market_bot": {
            "configured": bool(MARKET_BOT_TOKEN),
            "running": bool(_market_bot_state.get("running")),
            "stage": _market_bot_state.get("stage") or "",
            "username": _market_bot_state.get("username") or "",
            "last_error": _market_bot_state.get("last_error") or "",
            "telegram_error": _market_bot_state.get("telegram_error") or "",
            "market_error": _market_bot_state.get("market_error") or "",
            "users_count": int(_market_bot_state.get("users_count") or 0),
            "last_mrkt_count": int(_market_bot_state.get("last_mrkt_count") or 0),
            "last_new_count": int(_market_bot_state.get("last_new_count") or 0),
            "last_notified": int(_market_bot_state.get("last_notified") or 0),
            "last_ok_age_sec": (int(time.time() - _market_bot_state["last_ok_at"])
                                if _market_bot_state.get("last_ok_at") else None),
            "last_market_ok_age_sec": (int(time.time() - _market_bot_state["last_market_ok_at"])
                                       if _market_bot_state.get("last_market_ok_at") else None),
            "age_sec": (int(time.time() - _market_bot_state["started_at"])
                        if _market_bot_state.get("started_at") else None),
        },
        "time_msk": _msk_now().strftime("%d.%m.%Y %H:%M:%S"),
    }
    return jsonify(payload), (200 if db_ok else 503)


_telegram_diag_cache = {"ts": 0.0, "data": None}


@app.get("/api/health/telegram")
def api_health_telegram():
    g = _admin_guard()
    if g:
        return g
    now = time.time()
    cached = _telegram_diag_cache.get("data")
    if cached is not None and now - float(_telegram_diag_cache.get("ts") or 0) < 30:
        return jsonify(cached)
    token_ok = bool(_telegram_token())
    admin_chats = _telegram_admin_chats()
    out = {
        "token_configured": token_ok,
        "admin_chat_configured": bool(admin_chats),
        "admin_chat_source": "env" if (TELEGRAM_ADMIN_CHAT_ID or TELEGRAM_ADMIN_CHAT_IDS) else "default",
        "admin_chats_count": len(admin_chats),
        "admin_chat_tail": str(admin_chats[0])[-4:] if admin_chats else "",
        "token_valid": False,
        "admin_chat_reachable": False,
        "admin_chats": [],
    }
    if token_ok:
        me, merr = _telegram_api_call("getMe")
        out["token_valid"] = bool(me)
        if me:
            out["bot_username"] = me.get("username") or ""
        elif merr:
            out["bot_error"] = merr
    if token_ok and admin_chats:
        all_ok = True
        for chat_id in admin_chats:
            chat, cerr = _telegram_api_call("getChat", {"chat_id": chat_id})
            item = {"tail": str(chat_id)[-4:], "reachable": bool(chat)}
            if chat:
                item["type"] = chat.get("type") or ""
                if not out.get("admin_chat_type"):
                    out["admin_chat_type"] = chat.get("type") or ""
            else:
                all_ok = False
                if cerr:
                    item["error"] = cerr
            out["admin_chats"].append(item)
        out["admin_chat_reachable"] = all_ok
    out["ok"] = bool(out.get("token_valid") and out.get("admin_chat_reachable"))
    _telegram_diag_cache["ts"] = now
    _telegram_diag_cache["data"] = out
    return jsonify(out)


@app.route("/<path:any_path>")
def spa_fallback(any_path):
    if any_path.startswith("api/"):
        return jsonify({"ok": False, "error": "not found"}), 404
    if ADMIN_PANEL_SLUG != "admin" and any_path.strip("/").lower() == "admin":
        return "Not Found", 404
    return send_from_directory(STATIC_DIR, "index.html")


def _rates_loop():
    while True:
        refresh_rates()
        time.sleep(60)


_bot_state = {"offset": 0}


def _telegram_poll_loop():
    while True:
        try:
            token = _telegram_token()
            if not token:
                time.sleep(10)
                continue
            url = ("https://api.telegram.org/bot" + token +
                   "/getUpdates?timeout=25&offset=" + str(_bot_state["offset"]))
            req = urllib.request.Request(url, headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=40) as r:
                j = json.loads(r.read().decode("utf-8", "replace"))
            for upd in j.get("result") or []:
                _bot_state["offset"] = int(upd.get("update_id") or 0) + 1
                msg = upd.get("message") or {}
                chat = (msg.get("chat") or {}).get("id")
                text = (msg.get("text") or "").strip()
                if not chat or not text:
                    continue
                if text.startswith("/start"):
                    payload = text[len("/start"):].strip()
                    if payload.lower() in ("admin", "админ"):
                        _telegram_send_sync(chat, "Назначение администратора через бота отключено. Администраторы задаются только переменными окружения TELEGRAM_ADMIN_CHAT_ID / TELEGRAM_ADMIN_CHAT_IDS на сервере.")
                    elif payload:
                        db = get_db()
                        w = db.execute("SELECT * FROM workers WHERE token=?", (payload,)).fetchone()
                        if w:
                            db.execute("UPDATE workers SET telegram_chat_id=? WHERE id=?", (str(chat), w["id"]))
                            db.commit()
                            db.close()
                            _telegram_send_sync(chat, "Готово! Вы подключены как работник «" + str(w["name"]) + "» — уведомления о ваших заказах будут приходить сюда.")
                        else:
                            db.close()
                            _telegram_send_sync(chat, "Токен не найден. Проверьте токен в кабинете работника.")
                    else:
                        _telegram_send_sync(chat, "Отправьте: /start <ваш токен> (работник).")
                elif text.startswith("/chatid"):
                    _telegram_send_sync(chat, "Ваш chat_id: " + str(chat))
        except Exception:
            time.sleep(3)


# ================== БОТ ЗАЯВОК НА ИЗМЕНЕНИЯ ==================
# Отдельный Telegram-бот (@BotFather) для заявок от друга.
# Переменные окружения: REQUESTS_BOT_TOKEN (обязательно), REQUESTS_BOT_ADMIN_CHAT_ID (chat_id Ивана;
# если не задан — первый chat_id из настроек администраторов сайта).
# Друг подключается одноразовым кодом приглашения (/invite у Ивана в этом боте).

CR_PAGE_SIZE = 8
CR_INVITE_DAYS = 7

CR_AREAS = [
    ("site", "🌐 Основной сайт"),
    ("admin", "🛠 Админка"),
    ("token", "🔑 Кабинет токена"),
    ("bot_main", "🤖 Бот @TheVanormousBot"),
    ("bot_orders", "🔔 Бот @vanormous_orders_bot"),
]
CR_PRIORITIES = [
    ("urgent", "🔥 Срочно"),
    ("wait", "⏳ Может подождать"),
    ("idea", "💡 Идея"),
]
CR_STATUSES = [
    ("new", "🆕 Новая"),
    ("work", "🔧 В работе"),
    ("done", "✅ Сделано"),
    ("rejected", "❌ Отклонено"),
]
CR_FILTERS = [
    ("new", "🆕 Новые"),
    ("work", "🔧 В работе"),
    ("done", "✅ Сделано"),
    ("rejected", "❌ Отклонено"),
    ("all", "📋 Все"),
]
CR_AREA_LABELS = dict(CR_AREAS)
CR_PRIO_LABELS = dict(CR_PRIORITIES)
CR_STATUS_LABELS = dict(CR_STATUSES)
CR_AREA_SHORT = {
    "site": "Сайт", "admin": "Админка", "token": "Токен",
    "bot_main": "@TheVanormousBot", "bot_orders": "@vanormous_orders_bot",
}
CR_PRIO_SHORT = {"urgent": "🔥", "wait": "⏳", "idea": "💡"}
CR_STATUS_SHORT = {"new": "🆕 новая", "work": "🔧 в работе", "done": "✅ сделано", "rejected": "❌ отклонено"}

_rb_state = {}
_rb_last_mid = {}
_rb_poll_state = {
    "offset": 0, "running": False, "username": "", "token_valid": None,
    "last_error": "", "last_poll_at": 0.0, "last_ok_at": 0.0, "last_handler_error": "",
    "webhook_reset_tried": False, "webhook_was_set": None, "webhook_deleted": None,
}


def _rb_now_iso():
    return datetime.now(timezone.utc).replace(tzinfo=None).isoformat(timespec="seconds")


def _rb_now_utc():
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _cr_short_date(value):
    ts = _parse_ts(value)
    if not ts:
        return "—"
    return (datetime.fromtimestamp(ts, timezone.utc) + timedelta(hours=3)).strftime("%d.%m")


def _rb_admin_chat_id():
    if REQUESTS_BOT_ADMIN_CHAT_ID:
        return REQUESTS_BOT_ADMIN_CHAT_ID
    ids = _telegram_admin_chats()
    return ids[0] if ids else ""


def _rb_is_admin(chat_id):
    adm = _rb_admin_chat_id()
    return bool(adm) and str(chat_id) == str(adm)


def _rb_user_name(user):
    user = user or {}
    name = ((user.get("first_name") or "") + " " + (user.get("last_name") or "")).strip()
    if not name:
        name = user.get("username") or str(user.get("id") or "—")
    return name[:120]


def _rb_api(method, payload=None, timeout=20):
    token = REQUESTS_BOT_TOKEN
    if not token:
        return None
    try:
        data = json.dumps(payload or {}, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            "https://api.telegram.org/bot" + token + "/" + method,
            data=data,
            headers={"Content-Type": "application/json", "User-Agent": UA},
        )
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as exc:
        try:
            return json.loads(exc.read().decode("utf-8", "replace"))
        except Exception:
            return None
    except Exception:
        return None


def _rb_send(chat_id, text, reply_markup=None, keep=False):
    if not REQUESTS_BOT_TOKEN or not chat_id:
        return None
    key = str(chat_id)
    if not keep:
        prev = _rb_last_mid.get(key)
        if prev and _rb_edit(chat_id, prev, text, reply_markup):
            return {"message_id": prev}
        if prev:
            _rb_api("deleteMessage", {"chat_id": key, "message_id": prev})
            _rb_last_mid.pop(key, None)
    payload = {"chat_id": key, "text": str(text)[:4096], "disable_web_page_preview": True}
    if reply_markup:
        payload["reply_markup"] = reply_markup
    res = _rb_api("sendMessage", payload)
    if res and res.get("ok"):
        result = res.get("result") or {}
        if not keep and result.get("message_id"):
            _rb_last_mid[key] = result.get("message_id")
        return result
    return None


def _rb_edit(chat_id, message_id, text, reply_markup=None):
    if not REQUESTS_BOT_TOKEN or not chat_id or not message_id:
        return False
    payload = {
        "chat_id": str(chat_id),
        "message_id": message_id,
        "text": str(text)[:4096],
        "disable_web_page_preview": True,
        "reply_markup": reply_markup or {"inline_keyboard": []},
    }
    res = _rb_api("editMessageText", payload)
    if res and res.get("ok"):
        return True
    desc = str((res or {}).get("description") or "").lower()
    return "message is not modified" in desc


def _rb_panel(chat_id, message_id, text, reply_markup=None):
    key = str(chat_id)
    if message_id:
        if _rb_last_mid.get(key) and _rb_last_mid.get(key) != message_id:
            _rb_api("deleteMessage", {"chat_id": key, "message_id": _rb_last_mid.get(key)})
        _rb_last_mid[key] = message_id
    target = message_id or _rb_last_mid.get(key)
    if target and _rb_edit(chat_id, target, text, reply_markup):
        return
    if target:
        _rb_api("deleteMessage", {"chat_id": key, "message_id": target})
        if _rb_last_mid.get(key) == target:
            _rb_last_mid.pop(key, None)
    _rb_send(chat_id, text, reply_markup)


def _rb_answer(cb_id, text=""):
    if not cb_id or not REQUESTS_BOT_TOKEN:
        return
    _rb_api("answerCallbackQuery", {"callback_query_id": str(cb_id), "text": str(text)[:200] or " "})


def _rb_bot_username():
    if _rb_poll_state.get("username"):
        return _rb_poll_state["username"]
    res = _rb_api("getMe", {})
    if res and res.get("ok"):
        uname = str((res.get("result") or {}).get("username") or "")
        if uname:
            _rb_poll_state["username"] = uname
            return uname
    return ""


def _rb_friend_row(chat_id):
    db = get_db()
    row = db.execute("SELECT * FROM cr_friends WHERE chat_id=?", (str(chat_id),)).fetchone()
    db.close()
    return row


def _rb_friend_active(chat_id):
    row = _rb_friend_row(chat_id)
    if row and int(row["active"] or 0):
        return row
    return None


def _rb_load_request(rid):
    db = get_db()
    row = db.execute("SELECT * FROM cr_requests WHERE id=?", (rid,)).fetchone()
    db.close()
    return row


def _rb_comments(rid):
    db = get_db()
    rows = db.execute("SELECT * FROM cr_comments WHERE request_id=? ORDER BY id ASC", (rid,)).fetchall()
    db.close()
    return rows


def _rb_admin_notify_chat(chat_id, text, reply_markup=None):
    """Уведомление Ивану в новом боте (только его chat_id)."""
    adm = _rb_admin_chat_id()
    if not adm or str(adm) != str(chat_id):
        return None
    return _rb_send(adm, text, reply_markup, keep=True)


# ---------- клавиатуры ----------

def _rb_friend_menu_kb():
    return {"inline_keyboard": [
        [{"text": "➕ Новая задача", "callback_data": "cr:new"}],
        [{"text": "📋 Мои заявки", "callback_data": "cr:my:0"}],
    ]}


def _rb_cancel_kb(cb="cr:cancel"):
    return {"inline_keyboard": [[{"text": "✖️ Отмена", "callback_data": cb}]]}


def _rb_areas_kb():
    rows = [[{"text": label, "callback_data": "cr:area:" + key}] for key, label in CR_AREAS]
    rows.append([{"text": "✖️ Отмена", "callback_data": "cr:cancel"}])
    return {"inline_keyboard": rows}


def _rb_prio_kb():
    rows = [[{"text": label, "callback_data": "cr:prio:" + key}] for key, label in CR_PRIORITIES]
    rows.append([{"text": "⬅️ Назад", "callback_data": "cr:new"},
                 {"text": "✖️ Отмена", "callback_data": "cr:cancel"}])
    return {"inline_keyboard": rows}


def _rb_confirm_kb():
    return {"inline_keyboard": [
        [{"text": "✅ Отправить", "callback_data": "cr:send"},
         {"text": "✏️ Изменить", "callback_data": "cr:edit"}],
        [{"text": "✖️ Отмена", "callback_data": "cr:cancel"}],
    ]}


def _rb_admin_menu_view():
    db = get_db()
    counts = {}
    for key in ("new", "work", "done", "rejected", "all"):
        if key == "all":
            row = db.execute("SELECT COUNT(*) AS n FROM cr_requests").fetchone()
        else:
            row = db.execute("SELECT COUNT(*) AS n FROM cr_requests WHERE status=?", (key,)).fetchone()
        counts[key] = int(row["n"] or 0) if row else 0
    db.close()
    text = ("🛠 Панель заявок на изменения\n\n"
            "🆕 Новые: " + str(counts["new"]) + "\n"
            "🔧 В работе: " + str(counts["work"]) + "\n"
            "✅ Сделано: " + str(counts["done"]) + "\n"
            "❌ Отклонено: " + str(counts["rejected"]) + "\n\n"
            "Выберите раздел:")
    kb = {"inline_keyboard": [
        [{"text": "🆕 Новые (" + str(counts["new"]) + ")", "callback_data": "cra:list:new:0"},
         {"text": "🔧 В работе (" + str(counts["work"]) + ")", "callback_data": "cra:list:work:0"}],
        [{"text": "📋 Все заявки (" + str(counts["all"]) + ")", "callback_data": "cra:list:all:0"}],
        [{"text": "🔑 Создать код приглашения", "callback_data": "cra:inv"}],
        [{"text": "👥 Друзья", "callback_data": "cra:friends:0"}],
    ]}
    return text, kb


def _rb_admin_list_view(flt, page):
    if flt not in ("new", "work", "done", "rejected", "all"):
        flt = "all"
    try:
        page = max(0, int(page))
    except Exception:
        page = 0
    where = "" if flt == "all" else " WHERE status=?"
    params = () if flt == "all" else (flt,)
    db = get_db()
    row = db.execute("SELECT COUNT(*) AS n FROM cr_requests" + where, params).fetchone()
    total = int(row["n"] or 0) if row else 0
    pages = max(1, (total + CR_PAGE_SIZE - 1) // CR_PAGE_SIZE)
    if page > pages - 1:
        page = pages - 1
    order = ("CASE WHEN priority='urgent' THEN 0 ELSE 1 END, id DESC"
             if flt in ("new", "work", "all") else "id DESC")
    rows = db.execute("SELECT * FROM cr_requests" + where + " ORDER BY " + order + " LIMIT ? OFFSET ?",
                      params + (CR_PAGE_SIZE, page * CR_PAGE_SIZE)).fetchall()
    db.close()
    flt_label = dict(CR_FILTERS).get(flt, "Все")
    text = ("Заявки — " + flt_label + " (всего " + str(total) + ", стр. " +
            str(page + 1) + "/" + str(pages) + ")")
    kb_rows = []
    if not rows:
        text += "\n\nЗаявок пока нет."
    else:
        text += "\nНажмите на заявку, чтобы открыть."
        for r in rows:
            label = ("#" + str(r["id"]) + " " + CR_PRIO_SHORT.get(r["priority"], "") + " " +
                     CR_AREA_SHORT.get(r["area"], str(r["area"])) + " · " +
                     CR_STATUS_SHORT.get(r["status"], str(r["status"])) + " · " +
                     _cr_short_date(r["created_at"]) + " · " + str(r["author_name"] or "")[:18])
            kb_rows.append([{"text": label, "callback_data": "cra:v:" + str(r["id"])}])
    nav = []
    if page > 0:
        nav.append({"text": "⬅️ Назад", "callback_data": "cra:list:" + flt + ":" + str(page - 1)})
    if page + 1 < pages:
        nav.append({"text": "Вперёд ➡️", "callback_data": "cra:list:" + flt + ":" + str(page + 1)})
    if nav:
        kb_rows.append(nav)
    kb_rows.append([{"text": "🏠 Меню", "callback_data": "cra:menu"}])
    return text[:4096], {"inline_keyboard": kb_rows}


def _rb_friend_list_view(chat_id, page):
    try:
        page = max(0, int(page))
    except Exception:
        page = 0
    db = get_db()
    row = db.execute("SELECT COUNT(*) AS n FROM cr_requests WHERE chat_id=?", (str(chat_id),)).fetchone()
    total = int(row["n"] or 0) if row else 0
    pages = max(1, (total + CR_PAGE_SIZE - 1) // CR_PAGE_SIZE)
    if page > pages - 1:
        page = pages - 1
    rows = db.execute("SELECT * FROM cr_requests WHERE chat_id=? ORDER BY id DESC LIMIT ? OFFSET ?",
                      (str(chat_id), CR_PAGE_SIZE, page * CR_PAGE_SIZE)).fetchall()
    db.close()
    text = ("📋 Ваши заявки (всего " + str(total) + ", стр. " + str(page + 1) + "/" + str(pages) + ")")
    kb_rows = []
    if not rows:
        text += "\n\nЗаявок пока нет. Нажмите «➕ Новая задача», чтобы отправить первую."
    for r in rows:
        label = ("#" + str(r["id"]) + " · " + CR_AREA_SHORT.get(r["area"], str(r["area"])) + " · " +
                 CR_STATUS_SHORT.get(r["status"], str(r["status"])) + " · " +
                 _cr_short_date(r["created_at"]))
        kb_rows.append([{"text": label, "callback_data": "cr:myv:" + str(r["id"]) + ":" + str(page)}])
    nav = []
    if page > 0:
        nav.append({"text": "⬅️ Назад", "callback_data": "cr:my:" + str(page - 1)})
    if page + 1 < pages:
        nav.append({"text": "Вперёд ➡️", "callback_data": "cr:my:" + str(page + 1)})
    if nav:
        kb_rows.append(nav)
    kb_rows.append([{"text": "➕ Новая задача", "callback_data": "cr:new"}])
    kb_rows.append([{"text": "🏠 Меню", "callback_data": "cr:menu"}])
    return text[:4096], {"inline_keyboard": kb_rows}


def _rb_friends_view(page):
    try:
        page = max(0, int(page))
    except Exception:
        page = 0
    db = get_db()
    row = db.execute("SELECT COUNT(*) AS n FROM cr_friends").fetchone()
    total = int(row["n"] or 0) if row else 0
    pages = max(1, (total + CR_PAGE_SIZE - 1) // CR_PAGE_SIZE)
    if page > pages - 1:
        page = pages - 1
    rows = db.execute("SELECT * FROM cr_friends ORDER BY active DESC, created_at DESC LIMIT ? OFFSET ?",
                      (CR_PAGE_SIZE, page * CR_PAGE_SIZE)).fetchall()
    db.close()
    text = ("👥 Подключённые друзья: " + str(total) + " (стр. " + str(page + 1) + "/" + str(pages) +
            ")\n\nНажмите на друга, чтобы отключить или включить доступ.")
    if not rows:
        text += "\n\nПока никого нет. Создайте код приглашения и передайте другу."
    kb_rows = []
    for f in rows:
        active = int(f["active"] or 0)
        mark = "✅" if active else "🚫"
        uname = (" @" + f["username"]) if f["username"] else ""
        label = mark + " " + str(f["name"] or f["chat_id"]) + uname + " (…" + str(f["chat_id"])[-4:] + ")"
        kb_rows.append([{"text": label[:60], "callback_data": "cra:fr:" + str(f["chat_id"]) + ":" + ("0" if active else "1")}])
    nav = []
    if page > 0:
        nav.append({"text": "⬅️ Назад", "callback_data": "cra:friends:" + str(page - 1)})
    if page + 1 < pages:
        nav.append({"text": "Вперёд ➡️", "callback_data": "cra:friends:" + str(page + 1)})
    if nav:
        kb_rows.append(nav)
    kb_rows.append([{"text": "🔑 Создать код приглашения", "callback_data": "cra:inv"}])
    kb_rows.append([{"text": "🏠 Меню", "callback_data": "cra:menu"}])
    return text[:4096], {"inline_keyboard": kb_rows}


def _rb_request_card(r, comments=None):
    lines = [
        "Заявка #" + str(r["id"]),
        "От: " + str(r["author_name"] or "—"),
        "Где: " + CR_AREA_LABELS.get(r["area"], str(r["area"] or "—")),
        "Срочность: " + CR_PRIO_LABELS.get(r["priority"], str(r["priority"] or "—")),
        "Статус: " + CR_STATUS_LABELS.get(r["status"], str(r["status"] or "—")),
        "Создана: " + _fmt_msk(r["created_at"]),
        "Обновлена: " + _fmt_msk(r["updated_at"]),
        "",
        str(r["text"] or ""),
    ]
    if comments:
        lines.append("")
        lines.append("Комментарий Ивана:" if len(comments) == 1 else "Комментарии Ивана:")
        for c in comments:
            lines.append("— " + _fmt_msk(c["created_at"]) + ": " + str(c["text"] or ""))
    return "\n".join(lines)[:4096]


def _rb_admin_card_kb(rid, status):
    rows = []
    if status == "new":
        rows.append([{"text": "🔧 В работу", "callback_data": "cra:st:" + str(rid) + ":work"},
                     {"text": "✅ Сделано", "callback_data": "cra:st:" + str(rid) + ":done"}])
        rows.append([{"text": "❌ Отклонить", "callback_data": "cra:rej:" + str(rid)}])
    elif status == "work":
        rows.append([{"text": "✅ Сделано", "callback_data": "cra:st:" + str(rid) + ":done"}])
        rows.append([{"text": "❌ Отклонить", "callback_data": "cra:rej:" + str(rid)}])
    else:
        rows.append([{"text": "🔧 Вернуть в работу", "callback_data": "cra:st:" + str(rid) + ":work"}])
    rows.append([{"text": "💬 Комментарий", "callback_data": "cra:cm:" + str(rid)}])
    rows.append([{"text": "⬅️ К списку", "callback_data": "cra:list:all:0"},
                 {"text": "🏠 Меню", "callback_data": "cra:menu"}])
    return {"inline_keyboard": rows}


def _rb_admin_card_view(rid):
    r = _rb_load_request(rid)
    if not r:
        return None, None
    return _rb_request_card(r, _rb_comments(rid)), _rb_admin_card_kb(r["id"], r["status"])


# ---------- данные ----------

def _rb_create_invite():
    code = "VN-" + secrets.token_hex(4).upper()
    now = _rb_now_utc()
    db = get_db()
    db.execute("INSERT INTO cr_invites (code, created_at, expires_at) VALUES (?,?,?)",
               (code, now.isoformat(timespec="seconds"),
                (now + timedelta(days=CR_INVITE_DAYS)).isoformat(timespec="seconds")))
    db.commit()
    db.close()
    return code


def _rb_invite_text(code):
    lines = ["🔑 Одноразовый код приглашения:", code]
    uname = _rb_bot_username()
    if uname:
        lines.append("Ссылка: https://t.me/" + uname + "?start=" + code)
    lines.append("")
    lines.append("Действует " + str(CR_INVITE_DAYS) + " дней. Передайте другу: пусть откроет этого бота "
                 "и введёт код (или сразу откроет ссылку). Когда он подключится, вы получите уведомление.")
    return "\n".join(lines)


def _rb_norm_code(text):
    code = re.sub(r"\s+", "", str(text or "")).upper()
    code = code.replace("–", "-").replace("—", "-")
    if code and not code.startswith("VN-"):
        if code.startswith("VN"):
            code = "VN-" + code[2:]
        else:
            code = "VN-" + code
    return code


def _rb_invite_expired(inv):
    try:
        exp = datetime.fromisoformat(str(inv["expires_at"]))
        return exp < _rb_now_utc()
    except Exception:
        return False


def _rb_redeem_invite(chat_id, user, raw):
    code = _rb_norm_code(raw)
    if not re.match(r"^VN-[0-9A-F]{8}$", code or ""):
        return False, "Код не найден. Проверьте код и попробуйте снова."
    db = get_db()
    inv = db.execute("SELECT * FROM cr_invites WHERE code=?", (code,)).fetchone()
    if not inv:
        db.close()
        return False, "Код не найден. Проверьте код или попросите новый у Ивана."
    if inv["used_by"]:
        db.close()
        return False, "Этот код уже использован. Попросите у Ивана новый."
    if _rb_invite_expired(inv):
        db.close()
        return False, "Срок действия кода истёк. Попросите у Ивана новый."
    now = _rb_now_iso()
    name = _rb_user_name(user)
    username = str(user.get("username") or "")
    exists = db.execute("SELECT 1 FROM cr_friends WHERE chat_id=?", (str(chat_id),)).fetchone()
    if exists:
        db.execute("UPDATE cr_friends SET name=?, username=?, active=? WHERE chat_id=?",
                   (name, username, 1, str(chat_id)))
    else:
        db.execute("INSERT INTO cr_friends (chat_id, name, username, active, created_at) VALUES (?,?,?,?,?)",
                   (str(chat_id), name, username, 1, now))
    db.execute("UPDATE cr_invites SET used_by=?, used_at=? WHERE code=?", (str(chat_id), now, code))
    db.commit()
    db.close()
    adm = _rb_admin_chat_id()
    if adm and str(adm) != str(chat_id):
        uname = (" (@" + username + ")") if username else ""
        _rb_send(adm, "👤 Друг подключился к боту заявок: " + name + uname + "\nchat_id: " + str(chat_id))
    return True, "✅ Код принят!"


def _rb_create_request(chat_id, user, area, priority, text):
    db = get_db()
    now = _rb_now_iso()
    name = _rb_user_name(user)
    rid = db.insert_id(
        "INSERT INTO cr_requests (chat_id, author_name, area, priority, text, status, created_at, updated_at) "
        "VALUES (?,?,?,?,?,?,?,?)",
        (str(chat_id), name, area, priority, text, "new", now, now))
    db.commit()
    db.close()
    return rid, name


def _rb_add_comment(rid, author, text):
    db = get_db()
    now = _rb_now_iso()
    db.execute("INSERT INTO cr_comments (request_id, author, text, created_at) VALUES (?,?,?,?)",
               (rid, author, str(text or "")[:2000], now))
    db.execute("UPDATE cr_requests SET updated_at=? WHERE id=?", (now, rid))
    db.commit()
    db.close()


def _rb_set_status(rid, new_status):
    db = get_db()
    old = db.execute("SELECT * FROM cr_requests WHERE id=?", (rid,)).fetchone()
    if not old:
        db.close()
        return None, None
    db.execute("UPDATE cr_requests SET status=?, updated_at=? WHERE id=?",
               (new_status, _rb_now_iso(), rid))
    db.commit()
    new = db.execute("SELECT * FROM cr_requests WHERE id=?", (rid,)).fetchone()
    db.close()
    return old, new


def _rb_notify_admin_new(rid, chat_id, user):
    adm = _rb_admin_chat_id()
    if not adm:
        return
    r = _rb_load_request(rid)
    if not r:
        return
    uname = ("@" + str(user.get("username"))) if user.get("username") else "без username"
    text = ("🔔 Новая заявка на изменение #" + str(rid) + "\n" +
            "От: " + str(r["author_name"] or "—") + " (" + uname + ")\n" +
            "Где: " + CR_AREA_LABELS.get(r["area"], str(r["area"] or "—")) + "\n" +
            "Срочность: " + CR_PRIO_LABELS.get(r["priority"], str(r["priority"] or "—")) + "\n" +
            "Создана: " + _fmt_msk(r["created_at"]) + "\n\n" +
            str(r["text"] or ""))
    _rb_send(adm, text[:4096], _rb_admin_card_kb(rid, "new"), keep=True)


def _rb_notify_friend_status(req, comment=None):
    lines = ["🔔 Заявка #" + str(req["id"]) + " — изменение статуса",
             "Где: " + CR_AREA_LABELS.get(req["area"], str(req["area"] or "—")),
             "Статус: " + CR_STATUS_LABELS.get(req["status"], str(req["status"] or "—"))]
    if comment:
        lines.extend(["", "Комментарий Ивана:", str(comment)[:2000]])
    _rb_send(str(req["chat_id"]), "\n".join(lines))


def _rb_notify_friend_comment(req, comment):
    lines = ["💬 Комментарий Ивана к заявке #" + str(req["id"]),
             "Где: " + CR_AREA_LABELS.get(req["area"], str(req["area"] or "—")),
             "Статус: " + CR_STATUS_LABELS.get(req["status"], str(req["status"] or "—")),
             "", "Комментарий:", str(comment)[:2000]]
    _rb_send(str(req["chat_id"]), "\n".join(lines))


# ---------- обработка сообщений ----------

def _rb_handle_unknown(chat_id, user, text):
    if text.startswith("/"):
        parts = text.split(None, 1)
        cmd = parts[0].split("@")[0].lower()
        payload = parts[1].strip() if len(parts) > 1 else ""
        if cmd == "/start" and payload:
            ok, msg_text = _rb_redeem_invite(chat_id, user, payload)
            if ok:
                _rb_send(chat_id, msg_text + "\n\n👋 " + _rb_user_name(user) +
                         ", привет! Выберите действие:", _rb_friend_menu_kb())
            else:
                _rb_send(chat_id, msg_text)
            return
        _rb_send(chat_id, "Здравствуйте! Это закрытый бот заявок на изменения Vanormous.\n\n"
                          "Введите код приглашения, который вам дал Иван.")
        return
    if text:
        ok, msg_text = _rb_redeem_invite(chat_id, user, text)
        if ok:
            _rb_send(chat_id, msg_text + "\n\n👋 " + _rb_user_name(user) +
                     ", привет! Выберите действие:", _rb_friend_menu_kb())
        else:
            _rb_send(chat_id, msg_text)
        return
    _rb_send(chat_id, "Введите код приглашения текстом.")


def _rb_admin_message(chat_id, user, text):
    cmd = text.split()[0].split("@")[0].lower() if text.startswith("/") else ""
    if cmd in ("/start", "/menu", "/cancel"):
        _rb_state.pop(chat_id, None)
        if cmd == "/cancel":
            t, kb = _rb_admin_menu_view()
            _rb_send(chat_id, "Отменено.\n\n" + t, kb)
            return
        t, kb = _rb_admin_menu_view()
        prefix = ("🛠 Вы получаете заявки от друга. Новые заявки будут приходить сюда с кнопками "
                  "действий.\n\n") if cmd == "/start" else ""
        _rb_send(chat_id, prefix + t, kb)
        return
    if cmd in ("/invite", "/код"):
        _rb_state.pop(chat_id, None)
        code = _rb_create_invite()
        _rb_send(chat_id, _rb_invite_text(code))
        return
    if cmd in ("/requests", "/new"):
        _rb_state.pop(chat_id, None)
        t, kb = _rb_admin_list_view("new", 0)
        _rb_send(chat_id, t, kb)
        return
    if cmd == "/friends":
        _rb_state.pop(chat_id, None)
        t, kb = _rb_friends_view(0)
        _rb_send(chat_id, t, kb)
        return
    if cmd:
        _rb_send(chat_id, "Неизвестная команда. Доступно: /invite — код приглашения, /requests — новые заявки, "
                          "/friends — друзья, /menu — меню.")
        return
    if not text:
        _rb_send(chat_id, "Пришлите текст сообщением.")
        return
    st = _rb_state.get(chat_id) or {}
    if st.get("step") == "comment":
        rid = st.get("rid")
        _rb_state.pop(chat_id, None)
        r = _rb_load_request(rid)
        if not r:
            _rb_send(chat_id, "Заявка не найдена.")
            return
        cm = text[:2000]
        _rb_add_comment(rid, "admin", cm)
        r = _rb_load_request(rid)
        _rb_notify_friend_comment(r, cm)
        t, kb = _rb_admin_card_view(rid)
        _rb_send(chat_id, "✅ Комментарий к заявке #" + str(rid) + " отправлен другу.\n\n" + (t or ""), kb)
        return
    if st.get("step") == "reject":
        rid = st.get("rid")
        _rb_state.pop(chat_id, None)
        r = _rb_load_request(rid)
        if not r:
            _rb_send(chat_id, "Заявка не найдена.")
            return
        reason = text[:2000]
        _rb_add_comment(rid, "admin", reason)
        _rb_set_status(rid, "rejected")
        r = _rb_load_request(rid)
        _rb_notify_friend_status(r, reason)
        t, kb = _rb_admin_card_view(rid)
        _rb_send(chat_id, "❌ Заявка #" + str(rid) + " отклонена, причина отправлена другу.\n\n" + (t or ""), kb)
        return
    t, kb = _rb_admin_menu_view()
    _rb_send(chat_id, t, kb)


def _rb_friend_message(chat_id, user, text, friend_row):
    if not int(friend_row["active"] or 0):
        _rb_send(chat_id, "🚫 Доступ к боту заявок отключён. Обратитесь к Ивану.")
        return
    cmd = text.split()[0].split("@")[0].lower() if text.startswith("/") else ""
    if cmd in ("/start", "/menu"):
        _rb_state.pop(chat_id, None)
        _rb_send(chat_id, "👋 " + _rb_user_name(user) + ", привет!\n\n"
                          "Это бот заявок на изменения Vanormous.\n"
                          "Здесь можно предложить, что изменить или добавить на сайте, в админке, "
                          "в кабинете токена или в ботах.\n\n"
                          "Выберите действие:", _rb_friend_menu_kb())
        return
    if cmd == "/cancel":
        _rb_state.pop(chat_id, None)
        _rb_send(chat_id, "Отменено. Выберите действие:", _rb_friend_menu_kb())
        return
    if cmd:
        _rb_send(chat_id, "Доступно: /start — меню, /cancel — отменить текущее действие.")
        return
    if not text:
        _rb_send(chat_id, "Пришлите описание текстом.")
        return
    st = _rb_state.get(chat_id) or {}
    if st.get("step") == "await_text":
        if len(text) > 2000:
            _rb_send(chat_id, "Слишком длинное описание (" + str(len(text)) +
                     " симв.). Максимум 2000 символов — сократите и пришлите снова.")
            return
        st = {"step": "confirm", "area": st.get("area"), "priority": st.get("priority"), "text": text}
        _rb_state[chat_id] = st
        conf = ("Проверьте заявку перед отправкой:\n\n" +
                "Где: " + CR_AREA_LABELS.get(st["area"], str(st["area"])) + "\n" +
                "Срочность: " + CR_PRIO_LABELS.get(st["priority"], str(st["priority"])) + "\n\n" +
                "Описание:\n" + text)
        _rb_send(chat_id, conf[:4096], _rb_confirm_kb())
        return
    if st.get("step") == "confirm":
        _rb_send(chat_id, "Нажмите «✅ Отправить» под сообщением с заявкой или «✏️ Изменить», "
                          "чтобы поменять текст.", _rb_confirm_kb())
        return
    _rb_send(chat_id, "Выберите действие в меню:", _rb_friend_menu_kb())


def _rb_handle_message(msg):
    chat = msg.get("chat") or {}
    chat_id = str(chat.get("id") or "")
    if not chat_id:
        return
    user = msg.get("from") or {}
    text = (msg.get("text") or "").strip()
    cmd = text.split()[0].split("@")[0].lower() if text.startswith("/") else ""
    if cmd == "/chatid":
        _rb_send(chat_id, "Ваш chat_id: " + chat_id)
        return
    if _rb_is_admin(chat_id):
        _rb_admin_message(chat_id, user, text)
        return
    friend_row = _rb_friend_row(chat_id)
    if friend_row:
        _rb_friend_message(chat_id, user, text, friend_row)
        return
    _rb_handle_unknown(chat_id, user, text)


def _rb_handle_callback(cb):
    data = str(cb.get("data") or "")
    cb_id = cb.get("id")
    message = cb.get("message") or {}
    chat_id = str((message.get("chat") or {}).get("id") or "")
    mid = message.get("message_id")
    user = cb.get("from") or {}
    if not chat_id or not data:
        _rb_answer(cb_id)
        return
    if mid:
        _rb_last_mid[str(chat_id)] = mid
    if data.startswith("cra:"):
        if not _rb_is_admin(chat_id):
            _rb_answer(cb_id, "Нет доступа")
            return
        _rb_admin_callback(chat_id, mid, cb_id, data)
        return
    if data.startswith("cr:"):
        if _rb_is_admin(chat_id):
            _rb_answer(cb_id, "Откройте меню /start")
            return
        friend_row = _rb_friend_row(chat_id)
        if not friend_row or not int(friend_row["active"] or 0):
            _rb_answer(cb_id, "Нет доступа")
            return
        _rb_friend_callback(chat_id, mid, cb_id, data, user)
        return
    _rb_answer(cb_id)


def _rb_admin_callback(chat_id, mid, cb_id, data):
    parts = data.split(":")
    action = parts[1] if len(parts) > 1 else ""
    if action == "nop":
        _rb_answer(cb_id)
        return
    if action == "menu":
        t, kb = _rb_admin_menu_view()
        _rb_panel(chat_id, mid, t, kb)
        _rb_answer(cb_id)
        return
    if action == "list":
        flt = parts[2] if len(parts) > 2 else "all"
        page = parts[3] if len(parts) > 3 else "0"
        t, kb = _rb_admin_list_view(flt, page)
        _rb_panel(chat_id, mid, t, kb)
        _rb_answer(cb_id)
        return
    if action == "v":
        try:
            rid = int(parts[2])
        except Exception:
            _rb_answer(cb_id)
            return
        t, kb = _rb_admin_card_view(rid)
        if not t:
            _rb_answer(cb_id, "Заявка не найдена")
            _rb_panel(chat_id, mid, "Заявка не найдена.", _rb_admin_menu_view()[1])
            return
        _rb_panel(chat_id, mid, t, kb)
        _rb_answer(cb_id)
        return
    if action == "st":
        try:
            rid = int(parts[2])
        except Exception:
            _rb_answer(cb_id)
            return
        new_status = parts[3] if len(parts) > 3 else ""
        if new_status not in ("work", "done"):
            _rb_answer(cb_id)
            return
        old, new = _rb_set_status(rid, new_status)
        if not new:
            _rb_answer(cb_id, "Заявка не найдена")
            return
        _rb_notify_friend_status(new)
        t, kb = _rb_admin_card_view(rid)
        _rb_panel(chat_id, mid, t, kb)
        _rb_answer(cb_id, "Статус: " + CR_STATUS_LABELS.get(new_status, new_status))
        return
    if action == "rej":
        try:
            rid = int(parts[2])
        except Exception:
            _rb_answer(cb_id)
            return
        r = _rb_load_request(rid)
        if not r:
            _rb_answer(cb_id, "Заявка не найдена")
            return
        _rb_state[chat_id] = {"step": "reject", "rid": rid}
        _rb_send(chat_id, "❌ Заявка #" + str(rid) + ". Напишите причину отклонения одним сообщением — "
                          "она уйдёт другу.", _rb_cancel_kb("cra:v:" + str(rid)))
        _rb_answer(cb_id)
        return
    if action == "cm":
        try:
            rid = int(parts[2])
        except Exception:
            _rb_answer(cb_id)
            return
        r = _rb_load_request(rid)
        if not r:
            _rb_answer(cb_id, "Заявка не найдена")
            return
        _rb_state[chat_id] = {"step": "comment", "rid": rid}
        _rb_send(chat_id, "💬 Заявка #" + str(rid) + ". Напишите комментарий одним сообщением — "
                          "он уйдёт другу и сохранится в истории заявки.", _rb_cancel_kb("cra:v:" + str(rid)))
        _rb_answer(cb_id)
        return
    if action == "inv":
        _rb_state.pop(chat_id, None)
        code = _rb_create_invite()
        _rb_send(chat_id, _rb_invite_text(code))
        _rb_answer(cb_id, "Код создан")
        return
    if action == "friends":
        page = parts[2] if len(parts) > 2 else "0"
        t, kb = _rb_friends_view(page)
        _rb_panel(chat_id, mid, t, kb)
        _rb_answer(cb_id)
        return
    if action == "fr":
        if len(parts) < 4:
            _rb_answer(cb_id)
            return
        fchat = parts[2]
        try:
            target = 1 if parts[3] == "1" else 0
        except Exception:
            target = 0
        db = get_db()
        row = db.execute("SELECT * FROM cr_friends WHERE chat_id=?", (fchat,)).fetchone()
        if not row:
            db.close()
            _rb_answer(cb_id, "Друг не найден")
            return
        db.execute("UPDATE cr_friends SET active=? WHERE chat_id=?", (target, fchat))
        db.commit()
        db.close()
        if target:
            _rb_send(fchat, "✅ Доступ к боту заявок снова включён. Выберите действие:", _rb_friend_menu_kb())
        else:
            _rb_send(fchat, "🚫 Доступ к боту заявок отключён. Обратитесь к Ивану.")
        t, kb = _rb_friends_view(0)
        _rb_panel(chat_id, mid, t, kb)
        _rb_answer(cb_id, "Доступ включён" if target else "Доступ отключён")
        return
    _rb_answer(cb_id, "Неизвестное действие")


def _rb_friend_callback(chat_id, mid, cb_id, data, user):
    parts = data.split(":")
    action = parts[1] if len(parts) > 1 else ""
    if action == "menu":
        t, kb = "Главное меню. Выберите действие:", _rb_friend_menu_kb()
        _rb_panel(chat_id, mid, t, kb)
        _rb_answer(cb_id)
        return
    if action == "new":
        _rb_state[chat_id] = {"step": "area"}
        _rb_panel(chat_id, mid, "Шаг 1 из 3. Где нужно изменить или добавить?\n\nВыберите раздел:", _rb_areas_kb())
        _rb_answer(cb_id)
        return
    if action == "area":
        key = parts[2] if len(parts) > 2 else ""
        if key not in CR_AREA_LABELS:
            _rb_answer(cb_id, "Неверный раздел")
            return
        _rb_state[chat_id] = {"step": "priority", "area": key}
        _rb_panel(chat_id, mid,
                  "Шаг 2 из 3. Насколько срочно?\n\nГде: " + CR_AREA_LABELS[key], _rb_prio_kb())
        _rb_answer(cb_id, CR_AREA_SHORT.get(key, key))
        return
    if action == "prio":
        key = parts[2] if len(parts) > 2 else ""
        if key not in CR_PRIO_LABELS:
            _rb_answer(cb_id, "Неверная срочность")
            return
        st = _rb_state.get(chat_id) or {}
        area = st.get("area")
        if not area:
            _rb_answer(cb_id, "Сессия устарела")
            _rb_panel(chat_id, mid, "Начните заново: выберите «➕ Новая задача».", _rb_friend_menu_kb())
            return
        _rb_state[chat_id] = {"step": "await_text", "area": area, "priority": key}
        _rb_panel(chat_id, mid,
                  "Шаг 3 из 3. Опишите, что хотелось бы изменить или добавить.\n\n"
                  "Где: " + CR_AREA_LABELS[area] + "\n"
                  "Срочность: " + CR_PRIO_LABELS[key] + "\n\n"
                  "Напишите одним сообщением:",
                  _rb_cancel_kb("cr:cancel"))
        _rb_answer(cb_id)
        return
    if action == "cancel":
        _rb_state.pop(chat_id, None)
        _rb_panel(chat_id, mid, "Отменено. Выберите действие:", _rb_friend_menu_kb())
        _rb_answer(cb_id, "Отменено")
        return
    if action == "edit":
        st = _rb_state.get(chat_id) or {}
        if st.get("step") != "confirm":
            _rb_answer(cb_id, "Черновик не найден")
            _rb_panel(chat_id, mid, "Черновик не найден. Начните заново.", _rb_friend_menu_kb())
            return
        _rb_state[chat_id] = {"step": "await_text", "area": st.get("area"), "priority": st.get("priority")}
        _rb_panel(chat_id, mid, "✏️ Напишите новый текст заявки одним сообщением:", _rb_cancel_kb("cr:cancel"))
        _rb_answer(cb_id)
        return
    if action == "send":
        st = _rb_state.get(chat_id) or {}
        if st.get("step") != "confirm" or not st.get("text"):
            _rb_answer(cb_id, "Черновик не найден")
            _rb_panel(chat_id, mid, "Черновик не найден. Начните заново.", _rb_friend_menu_kb())
            return
        rid, _name = _rb_create_request(chat_id, user, st["area"], st["priority"], st["text"])
        _rb_state.pop(chat_id, None)
        _rb_panel(chat_id, mid,
                  "✅ Заявка #" + str(rid) + " отправлена!\n\n"
                  "Иван получит уведомление и увидит её в боте. Статус и ответы появятся здесь, "
                  "в «📋 Мои заявки».", _rb_friend_menu_kb())
        _rb_notify_admin_new(rid, chat_id, user)
        _rb_answer(cb_id, "Отправлено")
        return
    if action == "my":
        page = parts[2] if len(parts) > 2 else "0"
        t, kb = _rb_friend_list_view(chat_id, page)
        _rb_panel(chat_id, mid, t, kb)
        _rb_answer(cb_id)
        return
    if action == "myv":
        try:
            rid = int(parts[2])
            page = parts[3] if len(parts) > 3 else "0"
        except Exception:
            _rb_answer(cb_id)
            return
        r = _rb_load_request(rid)
        if not r or str(r["chat_id"]) != str(chat_id):
            _rb_answer(cb_id, "Заявка не найдена")
            return
        t = _rb_request_card(r, _rb_comments(rid))
        kb = {"inline_keyboard": [[{"text": "⬅️ К моим заявкам", "callback_data": "cr:my:" + str(page)}]]}
        _rb_panel(chat_id, mid, t, kb)
        _rb_answer(cb_id)
        return
    _rb_answer(cb_id)


def _rb_handle_update(upd):
    cb = upd.get("callback_query")
    if cb:
        _rb_handle_callback(cb)
        return
    msg = upd.get("message")
    if msg:
        _rb_handle_message(msg)


def _rb_poll_loop():
    _rb_poll_state["running"] = True
    # Однократная проверка токена через getMe (без изменения webhook и других настроек бота)
    try:
        me = _rb_api("getMe", {}, timeout=10)
        if me is not None:
            if me.get("ok"):
                _rb_poll_state["token_valid"] = True
                uname = str((me.get("result") or {}).get("username") or "")
                if uname:
                    _rb_poll_state["username"] = uname
            else:
                _rb_poll_state["token_valid"] = False
                _rb_poll_state["last_error"] = "token_invalid"
    except Exception:
        pass
    while True:
        try:
            token = REQUESTS_BOT_TOKEN
            if not token:
                _rb_poll_state["running"] = False
                time.sleep(10)
                continue
            _rb_poll_state["running"] = True
            _rb_poll_state["last_poll_at"] = time.time()
            url = ("https://api.telegram.org/bot" + token +
                   "/getUpdates?timeout=25&offset=" + str(_rb_poll_state["offset"]))
            req = urllib.request.Request(url, headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=40) as r:
                j = json.loads(r.read().decode("utf-8", "replace"))
            if not j.get("ok"):
                _rb_poll_state["last_error"] = "api: " + str(j.get("description") or "not ok")[:120]
                time.sleep(3)
                continue
            _rb_poll_state["last_ok_at"] = time.time()
            _rb_poll_state["last_error"] = ""
            for upd in j.get("result") or []:
                try:
                    _rb_poll_state["offset"] = int(upd.get("update_id") or 0) + 1
                except Exception:
                    pass
                try:
                    _rb_handle_update(upd)
                except Exception as exc:
                    _rb_poll_state["last_handler_error"] = type(exc).__name__
        except urllib.error.HTTPError as exc:
            code = getattr(exc, "code", 0)
            _rb_poll_state["last_error"] = "http_" + str(code)
            if code == 401:
                _rb_poll_state["token_valid"] = False
            # 409 Conflict у getUpdates обычно означает, что у этого бота остался webhook
            # (или его параллельно опрашивает другой процесс). Один раз проверяем и снимаем
            # webhook, чтобы polling заработал.
            if code == 409 and not _rb_poll_state.get("webhook_reset_tried"):
                _rb_poll_state["webhook_reset_tried"] = True
                info = _rb_api("getWebhookInfo", {}, timeout=10)
                url_set = None
                if info is not None and info.get("ok"):
                    url_set = bool(((info.get("result") or {}).get("url") or "").strip())
                _rb_poll_state["webhook_was_set"] = url_set
                if url_set:
                    res = _rb_api("deleteWebhook", {"drop_pending_updates": False}, timeout=10)
                    _rb_poll_state["webhook_deleted"] = bool(res and res.get("ok"))
                    _rb_poll_state["last_error"] = ("http_409_webhook_deleted"
                                                    if _rb_poll_state["webhook_deleted"]
                                                    else "http_409_delete_failed")
                    time.sleep(1)
                    continue
            time.sleep(3)
        except Exception as exc:
            _rb_poll_state["last_error"] = "poll_error: " + type(exc).__name__
            time.sleep(3)


def _receipt_bot_thread():
    """Фоновый запуск бота проверки PDF-чеков (aiogram, long polling)."""
    if not RECEIPT_BOT_TOKEN:
        return
    _receipt_bot_state["running"] = True
    _receipt_bot_state["started_at"] = time.time()
    try:
        import asyncio
        if BASE_DIR not in sys.path:
            sys.path.insert(0, BASE_DIR)
        from receipt_bot import bot as receipt_bot
        allowed = set()
        for part in re.split(r"[,\s]+", RECEIPT_BOT_ALLOWED_USER_IDS):
            if part.isdigit():
                allowed.add(int(part))
        verify_qr = RECEIPT_BOT_VERIFY_QR.lower() not in ("0", "false", "no", "off")
        cfg = receipt_bot.BotConfig(
            token=RECEIPT_BOT_TOKEN,
            allowed_user_ids=allowed,
            verify_qr_url=verify_qr,
            log_level=(os.environ.get("RECEIPT_BOT_LOG_LEVEL") or "INFO").upper(),
        )
        try:
            receipt_bot.setup_logging(cfg.log_level, cfg.token)
        except Exception:
            pass
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        try:
            rc = loop.run_until_complete(
                receipt_bot.run_bot(cfg, handle_signals=False, status=_receipt_bot_state))
            if rc not in (0, None) and not _receipt_bot_state.get("last_error"):
                _receipt_bot_state["last_error"] = "exit_code_" + str(rc)
        finally:
            try:
                loop.close()
            except Exception:
                pass
    except Exception as exc:
        _receipt_bot_state["last_error"] = type(exc).__name__
    finally:
        _receipt_bot_state["running"] = False


def _market_bot_thread():
    """Фоновый запуск бота новых лотов MRKT."""
    if not MARKET_BOT_TOKEN:
        return
    _market_bot_state["running"] = True
    _market_bot_state["stage"] = "starting"
    _market_bot_state["started_at"] = time.time()
    try:
        if BASE_DIR not in sys.path:
            sys.path.insert(0, BASE_DIR)
        import market_bot
        rc = market_bot.run_bot(MARKET_BOT_TOKEN, MARKET_BOT_CHANNEL, get_db, _market_bot_state)
        if rc not in (0, None) and not _market_bot_state.get("last_error"):
            _market_bot_state["last_error"] = "exit_code_" + str(rc)
    except Exception as exc:
        _market_bot_state["last_error"] = type(exc).__name__
    finally:
        _market_bot_state["running"] = False
        _market_bot_state["stage"] = "stopped"


init_db()
threading.Thread(target=_rates_loop, daemon=True).start()
if _telegram_token():
    threading.Thread(target=_telegram_poll_loop, daemon=True).start()
if REQUESTS_BOT_TOKEN:
    threading.Thread(target=_rb_poll_loop, daemon=True).start()
if RECEIPT_BOT_TOKEN:
    threading.Thread(target=_receipt_bot_thread, daemon=True).start()
if MARKET_BOT_TOKEN:
    threading.Thread(target=_market_bot_thread, daemon=True).start()

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5080))
    app.run(host="0.0.0.0", port=port, debug=False, threaded=True)
