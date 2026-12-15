import json
import os
import re
import sqlite3
import threading
import time
import urllib.request
from datetime import datetime

from flask import Flask, jsonify, request, send_from_directory

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
STATIC_DIR = os.path.join(BASE_DIR, "static")
DB_PATH = os.path.join(BASE_DIR, "orders.db")

MARKET_URL = "https://salestracker.tg/market"
BASE_URL = "https://salestracker.tg"
MARKUP = 0.02
REFRESH_SEC = 5
MODELS_TTL = 120

app = Flask(__name__, static_folder=None)

STATE = {
    "items": [],
    "updated": 0,
    "updated_text": "",
    "error": None,
    "ton_usd": 0.7078,
    "usd_rub": 83.36,
    "rates_updated": 0,
}
_lock = threading.Lock()
_models_cache = {}
_models_lock = threading.Lock()
_stop = threading.Event()


def http_get(url, timeout=25):
    req = urllib.request.Request(url, headers={
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Vanormous/1.0",
        "Accept-Language": "ru,en;q=0.9",
    })
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", "replace")


def cell_text(html):
    t = re.sub(r"<[^>]+>", " ", html)
    t = t.replace("&nbsp;", " ").replace("&amp;", "&")
    return re.sub(r"\s+", " ", t).strip()


def parse_num(text):
    t = (text or "").replace("\xa0", " ").replace(",", "").replace("$", "").strip()
    m = re.search(r"([+-]?\d+(?:\.\d+)?)\s*([MKBT])?", t.upper())
    if not m:
        return None
    val = float(m.group(1))
    suf = m.group(2)
    if suf == "K":
        val *= 1e3
    elif suf == "M":
        val *= 1e6
    elif suf == "B":
        val *= 1e9
    elif suf == "T":
        val *= 1e12
    return val


def parse_market(html):
    tables = re.findall(r"<table[\s\S]*?</table>", html)
    if not tables:
        return []
    rows = re.findall(r"<tr[\s\S]*?</tr>", tables[0])
    items = []
    for r in rows:
        cells = re.findall(r"<t[hd][\s\S]*?</t[hd]>", r)
        if len(cells) < 8:
            continue
        texts = [cell_text(c) for c in cells]
        if texts[0] == "#":
            continue
        slug_m = re.search(r'href="(/gifts/[a-z0-9\-]+)"', r)
        if not slug_m:
            continue
        slug = slug_m.group(1).rsplit("/", 1)[-1]
        items.append({
            "rank": int(parse_num(texts[0]) or 0),
            "slug": slug,
            "name": texts[1],
            "floor_ton": parse_num(texts[2]) or 0,
            "floor_usd": parse_num(texts[3]) or 0,
            "change": parse_num(texts[4]) if texts[4] not in ("", "—", "-") else None,
            "mcap_ton": parse_num(texts[5]) or 0,
            "volume_ton": parse_num(texts[6]) or 0,
            "supply": int(parse_num(texts[7]) or 0),
        })
    return items


def parse_collection(html):
    tables = re.findall(r"<table[\s\S]*?</table>", html)
    stats = {}
    models = []
    for t in tables:
        rows = re.findall(r"<tr[\s\S]*?</tr>", t)
        if not rows:
            continue
        head = [cell_text(c) for c in re.findall(r"<t[hd][\s\S]*?</t[hd]>", rows[0])]
        if head and head[0].lower() == "model":
            for r in rows[1:]:
                cells = [cell_text(c) for c in re.findall(r"<t[hd][\s\S]*?</t[hd]>", r)]
                if len(cells) >= 2:
                    models.append({
                        "name": cells[0],
                        "rarity": cells[1] if len(cells) > 1 else "",
                        "last_ton": parse_num(cells[2]) if len(cells) > 2 else None,
                    })
        else:
            for r in rows:
                cells = [cell_text(c) for c in re.findall(r"<t[hd][\s\S]*?</t[hd]>", r)]
                if len(cells) >= 2:
                    stats[cells[0]] = cells[1]
    return stats, models


def refresh_rates():
    try:
        raw = http_get("https://www.cbr-xml-daily.ru/daily_json.js", timeout=20)
        j = json.loads(raw)
        val = float(j["Valute"]["USD"]["Value"])
        with _lock:
            STATE["usd_rub"] = val
    except Exception:
        pass
    try:
        raw = http_get("https://api.coingecko.com/api/v3/simple/price?ids=the-open-network&vs_currencies=usd,rub", timeout=20)
        j = json.loads(raw)
        ton = j.get("the-open-network", {})
        if ton.get("usd"):
            with _lock:
                STATE["ton_usd"] = float(ton["usd"])
    except Exception:
        pass
    with _lock:
        STATE["rates_updated"] = time.time()


def refresh_market():
    try:
        html = http_get(MARKET_URL)
        items = parse_market(html)
        if not items:
            raise RuntimeError("empty market table")
        with _lock:
            STATE["items"] = items
            STATE["updated"] = time.time()
            STATE["updated_text"] = datetime.now().strftime("%H:%M:%S")
            STATE["error"] = None
        # средний курс TON из floor USD / floor TON, если CoinGecko недоступен
        samples = [(i["floor_usd"] / i["floor_ton"]) for i in items if i["floor_ton"] > 0 and i["floor_usd"] > 0]
        if samples and (time.time() - STATE["rates_updated"] > 120 or STATE["rates_updated"] == 0):
            avg = sum(samples) / len(samples)
            with _lock:
                if abs(avg - STATE["ton_usd"]) > 0.25 * STATE["ton_usd"] or STATE["rates_updated"] == 0:
                    STATE["ton_usd"] = avg
    except Exception as exc:
        with _lock:
            if not STATE["items"]:
                STATE["error"] = str(exc)


def bg_loop():
    last_rates = 0
    while not _stop.is_set():
        refresh_market()
        if time.time() - last_rates > 60:
            refresh_rates()
            last_rates = time.time()
        with _lock:
            has_err = STATE["error"] is not None
        _stop.wait(REFRESH_SEC if not has_err else 15)


_thread_started = False


def ensure_thread():
    global _thread_started
    if _thread_started:
        return
    _thread_started = True
    t = threading.Thread(target=bg_loop, daemon=True)
    t.start()


@app.get("/")
def index():
    return send_from_directory(STATIC_DIR, "index.html")


@app.get("/static/<path:path>")
def static_files(path):
    return send_from_directory(STATIC_DIR, path)


def decorate(items, ton_usd, usd_rub):
    out = []
    for it in items:
        price_ton = it["floor_ton"] * (1 + MARKUP) if it["floor_ton"] else 0
        out.append({
            **it,
            "price_ton": round(price_ton, 4),
            "price_usd": round(price_ton * ton_usd, 2),
            "price_rub": round(price_ton * ton_usd * usd_rub, 0),
        })
    return out


@app.get("/api/catalog")
def api_catalog():
    ensure_thread()
    with _lock:
        items = list(STATE["items"])
        ton_usd = STATE["ton_usd"]
        usd_rub = STATE["usd_rub"]
        updated = STATE["updated"]
        updated_text = STATE["updated_text"]
        error = STATE["error"]
    data = decorate(items, ton_usd, usd_rub)
    return jsonify({
        "ok": True,
        "count": len(data),
        "items": data,
        "rates": {"ton_usd": round(ton_usd, 4), "usd_rub": round(usd_rub, 2)},
        "markup": MARKUP,
        "refresh_sec": REFRESH_SEC,
        "updated": updated,
        "updated_text": updated_text,
        "error": error,
    })


@app.get("/api/models/<slug>")
def api_models(slug):
    ensure_thread()
    slug = re.sub(r"[^a-z0-9\-]", "", slug.lower())
    if not slug:
        return jsonify({"ok": False, "error": "bad slug"}), 400
    now = time.time()
    with _models_lock:
        cached = _models_cache.get(slug)
    if cached and now - cached[0] < MODELS_TTL:
        return jsonify(cached[1])

    try:
        html = http_get(f"{BASE_URL}/gifts/{slug}")
        stats, models = parse_collection(html)
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 502

    with _lock:
        ton_usd = STATE["ton_usd"]
        usd_rub = STATE["usd_rub"]
        items = {i["slug"]: i for i in STATE["items"]}

    base = items.get(slug, {})
    floor_ton = base.get("floor_ton") or (parse_num(stats.get("Floor", "")) or 0)

    m_out = []
    for m in models:
        p_ton = (m["last_ton"] or 0) * (1 + MARKUP)
        m_out.append({
            "name": m["name"],
            "rarity": m["rarity"],
            "last_ton": m["last_ton"],
            "price_ton": round(p_ton, 4),
            "price_usd": round(p_ton * ton_usd, 2),
            "price_rub": round(p_ton * ton_usd * usd_rub, 0),
        })

    payload = {
        "ok": True,
        "slug": slug,
        "name": base.get("name", slug),
        "stats": stats,
        "floor_ton": floor_ton,
        "models": m_out,
    }
    with _models_lock:
        _models_cache[slug] = (time.time(), payload)
    return jsonify(payload)


def get_db():
    db = sqlite3.connect(DB_PATH)
    db.row_factory = sqlite3.Row
    return db


def init_db():
    db = get_db()
    db.execute("""
        CREATE TABLE IF NOT EXISTS orders (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            public_id TEXT UNIQUE,
            created_at TEXT,
            slug TEXT,
            item_name TEXT,
            model TEXT,
            price_ton REAL,
            price_usd REAL,
            price_rub REAL,
            currency TEXT,
            contact TEXT,
            method TEXT,
            comment TEXT,
            status TEXT
        )
    """)
    db.commit()
    db.close()


@app.post("/api/order")
def api_order():
    data = request.get_json(force=True, silent=True) or {}
    name = (data.get("item_name") or "").strip()
    contact = (data.get("contact") or "").strip()
    if not name or len(contact) < 2:
        return jsonify({"ok": False, "error": "Укажите товар и контакт для связи"}), 400
    slug = (data.get("slug") or "").strip()
    model = (data.get("model") or "").strip()
    try:
        price_ton = float(data.get("price_ton") or 0)
        price_usd = float(data.get("price_usd") or 0)
        price_rub = float(data.get("price_rub") or 0)
    except (TypeError, ValueError):
        price_ton = price_usd = price_rub = 0
    currency = (data.get("currency") or "RUB").upper()
    method = (data.get("method") or "").strip()
    comment = (data.get("comment") or "").strip()[:500]

    db = get_db()
    cur = db.execute(
        "INSERT INTO orders (created_at, slug, item_name, model, price_ton, price_usd, price_rub, currency, contact, method, comment, status)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (datetime.now().isoformat(timespec="seconds"), slug, name, model, price_ton, price_usd,
         price_rub, currency, contact, method, comment, "ожидает оплаты"),
    )
    oid = cur.lastrowid
    public_id = f"VN-{1000 + oid}"
    db.execute("UPDATE orders SET public_id=? WHERE id=?", (public_id, oid))
    db.commit()
    db.close()
    return jsonify({
        "ok": True,
        "order_id": public_id,
        "status": "ожидает оплаты",
        "message": "Заказ принят. Оплата будет подключена на следующем этапе — мы свяжемся с вами по указанному контакту.",
    })


@app.get("/api/orders")
def api_orders():
    db = get_db()
    rows = db.execute("SELECT * FROM orders ORDER BY id DESC LIMIT 50").fetchall()
    db.close()
    return jsonify({"ok": True, "orders": [dict(r) for r in rows]})


init_db()
ensure_thread()

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5060))
    app.run(host="0.0.0.0", port=port, debug=False, threaded=True)
