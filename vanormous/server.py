import json
import os
import re
import sqlite3
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime

from flask import Flask, jsonify, request, send_from_directory

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
STATIC_DIR = os.path.join(BASE_DIR, "static")
DB_PATH = os.path.join(BASE_DIR, "orders.db")

ORIGIN = "https://salestracker.tg"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/126 Safari/537.36")

# Наценки/комиссии, % от цены лота на бирже
SHOP_FEE_PCT = 2.0      # комиссия магазина
TRADER_FEE_PCT = 5.0    # комиссия трейдера
WITHDRAW_FEE_PCT = 1.0  # комиссия за вывод с биржи
REFRESH_SEC = 5

# Реквизиты для оплаты
SBP_PHONE = "+7 928 842 4272"        # СБП, строго Т-Банк
SBP_BANK = "Т-Банк"
SBP_RECIPIENT = "Максим.М."
TON_WALLET = "UQB1MdYPbFEvZhB5Ib2-qPgYr7mCOhhQiUv_q6_4pxJICYdh"

app = Flask(__name__, static_folder=None)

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
    total = base + trader + withdraw + shop
    r = rates()
    return {
        "base_ton": round(base, 2),
        "trader_fee_ton": round(trader, 2),
        "withdraw_fee_ton": round(withdraw, 2),
        "shop_fee_ton": round(shop, 2),
        "total_ton": round(total, 2),
        "total_usd": round(total * r["ton_usd"], 2),
        "total_rub": round(total * r["ton_usd"] * r["usd_rub"], 0),
    }


def _f(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


def decorate_lot(it):
    listing = it.get("listing") or {}
    price = _f(listing.get("price"))
    md = it.get("model") or {}
    bd = it.get("backdrop") or {}
    sy = it.get("symbol") or {}
    return {
        "id": f"{it.get('gift_slug')}-{it.get('serial')}",
        "slug": it.get("gift_slug"),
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
        "venue": listing.get("venue"),
        "listing_url": listing.get("url"),
        "nft_url": it.get("nft_url"),
        "last_sale": it.get("last_sale"),
        "listed_at": listing.get("listed_at"),
        "updated_at": it.get("updated_at"),
        "price": fees(price) if price else None,
        "fees_cfg": {"shop": SHOP_FEE_PCT, "trader": TRADER_FEE_PCT, "withdraw": WITHDRAW_FEE_PCT},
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
    return {
        "slug": c.get("slug"),
        "name": c.get("name"),
        "image": c.get("still_url"),
        "floor_ton": round(floor, 2),
        "last_sale_ton": round(_f(c.get("last_sale_price")), 2),
        "change": _f(chg) if chg not in (None, "") else None,
        "volume_24h": round(_f(c.get("volume_24h")), 2),
        "sales_count": c.get("sales_count"),
        "upgraded_count": c.get("upgraded_count"),
        "fees": fees(floor) if floor else None,
    }


@app.get("/")
def index():
    return send_from_directory(STATIC_DIR, "index.html")


@app.get("/static/<path:path>")
def static_files(path):
    return send_from_directory(STATIC_DIR, path)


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
        "fees_cfg": {"shop": SHOP_FEE_PCT, "trader": TRADER_FEE_PCT, "withdraw": WITHDRAW_FEE_PCT},
        "refresh_sec": REFRESH_SEC,
        "updated_text": datetime.now().strftime("%H:%M:%S"),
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
            "venue": flm.get("venue"),
        })
    models.sort(key=lambda x: (x["floor_ton"] or 999999, x["name"] or ""))
    return jsonify({
        "ok": True,
        "slug": info.get("slug") or slug,
        "name": info.get("name"),
        "image": info.get("still_url"),
        "last_sale_ton": round(_f(info.get("last_sale_price")), 2),
        "volume_24h": round(_f(info.get("volume_24h")), 2),
        "sales_count": info.get("sales_count"),
        "average_ton": round(_f(info.get("average")), 2),
        "highest_ton": round(_f(info.get("highest")), 2),
        "models": models,
        "rates": rates(),
        "updated_text": datetime.now().strftime("%H:%M:%S"),
    })


@app.get("/api/lots/<slug>")
def api_lots(slug):
    slug = re.sub(r"[^a-z0-9\-]", "", slug.lower())[:80]
    if not slug:
        return jsonify({"ok": False, "error": "bad slug"}), 400
    model = (request.args.get("model") or "").strip()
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
    if cursor:
        params["cursor"] = cursor
    key = f"lots:{slug}:{model}:{sort}:{cursor}:{limit}"
    try:
        j = cached(key, 4, lambda: api_get("/v1/nfts", params))
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 502
    items = [decorate_lot(it) for it in (j.get("items") or [])]
    return jsonify({
        "ok": True,
        "slug": slug,
        "model": model,
        "items": items,
        "next_cursor": j.get("next_cursor"),
        "rates": rates(),
        "updated_text": datetime.now().strftime("%H:%M:%S"),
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
            serial TEXT,
            base_ton REAL,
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
    cols = {r[1] for r in db.execute("PRAGMA table_info(orders)").fetchall()}
    for col, typ in [("serial", "TEXT"), ("base_ton", "REAL")]:
        if col not in cols:
            db.execute(f"ALTER TABLE orders ADD COLUMN {col} {typ}")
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
    serial = str(data.get("serial") or "").strip()
    try:
        base_ton = float(data.get("base_ton") or 0)
        price_ton = float(data.get("price_ton") or 0)
        price_usd = float(data.get("price_usd") or 0)
        price_rub = float(data.get("price_rub") or 0)
    except (TypeError, ValueError):
        base_ton = price_ton = price_usd = price_rub = 0
    method_raw = (data.get("method") or "").strip()
    if "TON" in method_raw.upper():
        method = "TON"
        currency = "TON"
    else:
        method = "СБП"
        currency = "RUB"
    if not price_usd and price_ton:
        price_usd = round(price_ton * rates().get("ton_usd", 0), 2)
    comment = (data.get("comment") or "").strip()[:500]

    if method == "TON":
        amount = round(price_ton, 2)
        payment = {
            "method": "TON",
            "title": "TON — кошелёк",
            "currency": "TON",
            "amount": amount,
            "wallet": TON_WALLET,
        }
        message = (f"Заказ принят. Переведите {amount} TON на кошелёк {TON_WALLET} — "
                   "после поступления оплаты с вами свяжутся по указанному контакту.")
    else:
        amount = int(round(price_rub))
        payment = {
            "method": "СБП",
            "title": "СБП — Т-Банк",
            "currency": "RUB",
            "amount": amount,
            "phone": SBP_PHONE,
            "bank": SBP_BANK,
            "recipient": SBP_RECIPIENT,
        }
        message = (f"Заказ принят. Переведите {amount} ₽ по СБП на номер {SBP_PHONE} "
                   f"(строго Т-Банк, получатель {SBP_RECIPIENT}) — после поступления оплаты "
                   "с вами свяжутся по указанному контакту.")

    db = get_db()
    cur = db.execute(
        "INSERT INTO orders (created_at, slug, item_name, model, serial, base_ton, price_ton, price_usd, price_rub, currency, contact, method, comment, status)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (datetime.now().isoformat(timespec="seconds"), slug, name, model, serial, base_ton,
         price_ton, price_usd, price_rub, currency, contact, method, comment, "ожидает оплаты"),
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
        "method": method,
        "currency": currency,
        "payment": payment,
        "message": message,
    })


@app.post("/api/order/confirm")
def api_order_confirm():
    data = request.get_json(force=True, silent=True) or {}
    order_id = str(data.get("order_id") or "").strip()
    if not order_id:
        return jsonify({"ok": False, "error": "Не указан номер заказа"}), 400
    db = get_db()
    row = db.execute("SELECT id, status FROM orders WHERE public_id=?", (order_id,)).fetchone()
    if not row:
        db.close()
        return jsonify({"ok": False, "error": "Заказ не найден"}), 404
    db.execute("UPDATE orders SET status=? WHERE id=?", ("оплата подтверждена", row["id"]))
    db.commit()
    db.close()
    return jsonify({
        "ok": True,
        "order_id": order_id,
        "status": "оплата подтверждена",
        "message": "Спасибо! Мы проверим поступление средств и свяжемся с вами по указанному контакту.",
    })


@app.get("/api/orders")
def api_orders():
    db = get_db()
    rows = db.execute("SELECT * FROM orders ORDER BY id DESC LIMIT 50").fetchall()
    db.close()
    return jsonify({"ok": True, "orders": [dict(r) for r in rows]})


@app.route("/<path:any_path>")
def spa_fallback(any_path):
    if any_path.startswith("api/"):
        return jsonify({"ok": False, "error": "not found"}), 404
    return send_from_directory(STATIC_DIR, "index.html")


def _rates_loop():
    while True:
        refresh_rates()
        time.sleep(60)


init_db()
threading.Thread(target=_rates_loop, daemon=True).start()

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5080))
    app.run(host="0.0.0.0", port=port, debug=False, threaded=True)
