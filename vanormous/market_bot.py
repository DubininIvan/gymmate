# -*- coding: utf-8 -*-
"""MRKT Radar — многопользовательский Telegram-бот новых лотов MRKT.

Возможности:
  * доступ только после подписки на канал (проверка через getChatMember);
  * включение/выключение уведомлений, автопауза после 2 часов неактивности;
  * фильтры: коллекции, модели, фоны, узоры (мультивыбор), максимальная цена,
    «ниже флора»;
  * экран «Подходящие сейчас» с выбором сортировки (новые / дешевле / дороже /
    сильнее ниже флора);
  * кнопка «Как работает бот» с объяснением;
  * раздел «Поблагодарить» — интерфейс Stars/TON без подключённой оплаты.

Данные о лотах MRKT берутся из публичного API salestracker.tg (venue == "mrkt").
Модуль не зависит от Flask: сервер передаёт функцию get_db() и словарь состояния.
"""
from __future__ import annotations

import copy
import datetime as _dt
import json
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

ST_ORIGIN = "https://salestracker.tg"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/126 Safari/537.36")

PAGE_SIZE = 8
ACTIVITY_PAUSE_SEC = 2 * 3600
SEEN_TTL_SEC = 24 * 3600
# API salestracker.tg принимает limit от 1 до 48 (50+ возвращает HTTP 400)
RECENT_LIMIT = 48
RECENT_PAGES = 2
POLL_SEC = max(3.0, float(os.environ.get("MARKET_BOT_POLL_SEC") or 8))

CATEGORIES = {
    "col": {"title": "Коллекции", "emoji": "🎁", "list_key": "collections", "kind": "collection", "search_step": "search_col"},
    "mod": {"title": "Модели", "emoji": "🧩", "list_key": "models", "kind": "values", "search_step": "search_mod"},
    "bg": {"title": "Фоны", "emoji": "🎨", "list_key": "backdrops", "kind": "values", "search_step": "search_bg"},
    "pat": {"title": "Узоры", "emoji": "✨", "list_key": "patterns", "kind": "values", "search_step": "search_pat"},
}
SEARCH_STEPS = {cfg["search_step"]: cat for cat, cfg in CATEGORIES.items()}

SORT_OPTIONS = [
    ("new", "🆕 Сначала новые"),
    ("price_asc", "💰 Сначала дешёвые"),
    ("price_desc", "💎 Сначала дорогие"),
    ("discount", "📉 Сильнее ниже флора"),
]
SORT_LABELS = dict(SORT_OPTIONS)

DEFAULT_FILTERS = {
    "collections": [],
    "models": [],
    "backdrops": [],
    "patterns": [],
    "max_price": None,
    "below_floor": False,
    "sort": "new",
}

HELP_EXTRA = (
    "Пауза: если не заходить в бота 2 часа, уведомления приостанавливаются. "
    "Любое сообщение или нажатие кнопки снова включает их."
)


def _now_iso() -> str:
    return _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="seconds")


def _parse_iso(value) -> _dt.datetime | None:
    try:
        dt = _dt.datetime.fromisoformat(str(value or "").replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=_dt.timezone.utc)
        return dt
    except Exception:
        return None


def _is_active(row) -> bool:
    dt = _parse_iso(row["last_activity_at"])
    if dt is None:
        return False
    return (_dt.datetime.now(_dt.timezone.utc) - dt).total_seconds() <= ACTIVITY_PAUSE_SEC


def _f(value) -> float:
    try:
        return float(str(value).replace(",", ".").replace(" ", ""))
    except Exception:
        return 0.0


def _fmt_price(value: float) -> str:
    text = f"{float(value):.2f}".rstrip("0").rstrip(".")
    return text + " TON"


def _fmt_pct(value: float) -> str:
    return f"{float(value):g}%"


def _name_of(obj) -> str:
    if isinstance(obj, dict):
        return str(obj.get("name") or "").strip()
    return str(obj or "").strip()


def _venue(item) -> str:
    listing = item.get("listing") or {}
    raw = (listing.get("venue") or item.get("venue") or item.get("market")
           or item.get("marketplace") or "")
    return re.sub(r"[^a-z0-9]", "", str(raw).lower())


def _lot_from_item(item) -> dict | None:
    if _venue(item) != "mrkt":
        return None
    listing = item.get("listing") or {}
    price = _f(listing.get("price"))
    if price <= 0:
        return None
    slug = str(item.get("gift_slug") or "").strip()
    serial = str(item.get("serial") or "").strip()
    if not slug:
        return None
    gift_name = str(item.get("gift_name") or slug)
    title = str(item.get("title") or (gift_name + (" #" + serial if serial else "")))
    image = (item.get("thumb_url") or item.get("image_url") or item.get("art_url") or "")
    return {
        "key": f"{slug}:{serial}:{price:.2f}",
        "slug": slug,
        "serial": serial,
        "name": gift_name,
        "title": title,
        "model": _name_of(item.get("model")),
        "backdrop": _name_of(item.get("backdrop")),
        "pattern": _name_of(item.get("symbol")),
        "price": round(price, 2),
        "url": str(listing.get("url") or item.get("nft_url") or ""),
        "image": str(image),
        "updated_at": str(item.get("updated_at") or ""),
    }


def _default_filters() -> dict:
    return copy.deepcopy(DEFAULT_FILTERS)


def _normalize_filters(raw) -> dict:
    filters = _default_filters()
    try:
        data = json.loads(raw) if isinstance(raw, str) and raw else (raw or {})
    except Exception:
        data = {}
    if not isinstance(data, dict):
        data = {}
    cols = data.get("collections") or []
    if isinstance(cols, list):
        out = []
        seen = set()
        for c in cols:
            if isinstance(c, dict) and c.get("slug") and c["slug"] not in seen:
                seen.add(c["slug"])
                out.append({"slug": str(c["slug"]), "name": str(c.get("name") or c["slug"])})
        filters["collections"] = out
    for key in ("models", "backdrops", "patterns"):
        vals = data.get(key) or []
        if isinstance(vals, list):
            filters[key] = [str(v) for v in vals if str(v).strip()]
    mp = data.get("max_price")
    if mp is not None and mp != "":
        try:
            filters["max_price"] = round(float(mp), 2)
        except Exception:
            filters["max_price"] = None
    filters["below_floor"] = bool(data.get("below_floor"))
    sort = str(data.get("sort") or "new")
    filters["sort"] = sort if sort in SORT_LABELS else "new"
    return filters


# ---------------------------------------------------------------------------
# Клиент данных salestracker.tg (MRKT)
# ---------------------------------------------------------------------------

class MarketClient:
    def __init__(self):
        self._lock = threading.Lock()
        self._tok_value = None
        self._tok_expires = 0.0
        self._cache = {}

    def _headers(self, token=None):
        h = {
            "User-Agent": UA,
            "Accept": "application/json, text/plain, */*",
            "Accept-Language": "ru,en;q=0.9",
            "Origin": ST_ORIGIN,
            "Referer": ST_ORIGIN + "/market",
        }
        if token:
            h["X-St-Token"] = token
        return h

    def _session(self, force=False):
        with self._lock:
            if not force and self._tok_value and self._tok_expires - time.time() > 30:
                return self._tok_value
        req = urllib.request.Request(ST_ORIGIN + "/v1/session", headers=self._headers())
        with urllib.request.urlopen(req, timeout=20) as r:
            j = json.loads(r.read().decode("utf-8", "replace"))
        tok = j.get("token")
        exp = float(j.get("expires") or 0)
        if not tok:
            raise RuntimeError("no session token")
        with self._lock:
            self._tok_value = tok
            self._tok_expires = exp
        return tok

    def _get(self, path, params=None, retry=True):
        url = ST_ORIGIN + path
        if params:
            q = {k: v for k, v in params.items() if v not in (None, "")}
            if q:
                url += "?" + urllib.parse.urlencode(q)
        req = urllib.request.Request(url, headers=self._headers(self._session()))
        try:
            with urllib.request.urlopen(req, timeout=25) as r:
                return json.loads(r.read().decode("utf-8", "replace"))
        except urllib.error.HTTPError as exc:
            if exc.code == 401 and retry:
                self._session(force=True)
                return self._get(path, params, retry=False)
            raise

    def _cached(self, key, ttl, fn):
        now = time.time()
        with self._lock:
            item = self._cache.get(key)
            if item and now - item[0] < ttl:
                return item[1]
        value = fn()
        with self._lock:
            self._cache[key] = (now, value)
            if len(self._cache) > 300:
                cutoff = now - 3600
                self._cache = {k: v for k, v in self._cache.items() if v[0] >= cutoff}
        return value

    def fetch_recent_mrkt(self) -> list:
        def load():
            lots = []
            seen_keys = set()
            cursor = None
            for _ in range(RECENT_PAGES):
                params = {"for_sale": "true", "sort": "recent", "limit": RECENT_LIMIT}
                if cursor:
                    params["cursor"] = cursor
                j = self._get("/v1/nfts", params)
                items = j.get("items") or []
                for item in items:
                    lot = _lot_from_item(item)
                    if lot and lot["key"] not in seen_keys:
                        seen_keys.add(lot["key"])
                        lots.append(lot)
                cursor = j.get("next_cursor")
                if not cursor or not items:
                    break
            return lots
        return self._cached("recent_mrkt", 4, load)

    def fetch_collections(self) -> list:
        def load():
            out, cursor = [], None
            for _ in range(8):
                params = {"limit": 100}
                if cursor:
                    params["cursor"] = cursor
                j = self._get("/v1/collections", params)
                out.extend(j.get("items") or [])
                cursor = j.get("next_cursor")
                if not cursor:
                    break
            res, seen = [], set()
            for c in out:
                slug = str(c.get("slug") or "").strip()
                if not slug or slug in seen:
                    continue
                seen.add(slug)
                res.append({"slug": slug, "name": str(c.get("name") or slug)})
            res.sort(key=lambda x: x["name"].casefold())
            return res
        return self._cached("collections", 600, load)

    def fetch_collection_options(self, slugs: list) -> dict:
        models, backdrops, patterns = set(), set(), set()

        def load_one(slug):
            models_l, backdrops_l, patterns_l = set(), set(), set()
            info = self._get(f"/v1/collections/{slug}")
            for m in info.get("models") or []:
                name = _name_of(m)
                if name:
                    models_l.add(name)
            try:
                floors = self._get(f"/v1/collections/{slug}/floors")
            except Exception:
                floors = {}
            for m in floors.get("models") or []:
                name = _name_of(m)
                if name:
                    models_l.add(name)
            for sym in floors.get("symbols") or []:
                name = _name_of(sym)
                if name:
                    patterns_l.add(name)
            try:
                bds = self._get(f"/v1/collections/{slug}/backdrops")
            except Exception:
                bds = {}
            for b in bds.get("backdrops") or []:
                name = _name_of(b)
                if name:
                    backdrops_l.add(name)
            return {"models": sorted(models_l), "backdrops": sorted(backdrops_l),
                    "patterns": sorted(patterns_l)}

        clean = []
        for slug in slugs or []:
            s = re.sub(r"[^a-z0-9\-]", "", str(slug).lower())
            if s and s not in clean:
                clean.append(s)
        for slug in clean[:8]:
            try:
                opt = self._cached("opts:" + slug, 600, lambda s=slug: load_one(s))
            except Exception:
                continue
            models.update(opt.get("models") or [])
            backdrops.update(opt.get("backdrops") or [])
            patterns.update(opt.get("patterns") or [])
        return {"models": sorted(models), "backdrops": sorted(backdrops), "patterns": sorted(patterns)}

    def fetch_floor_prices(self, lot: dict) -> list:
        key = "floor:%s|%s|%s|%s" % (lot.get("slug"), lot.get("model"), lot.get("backdrop"), lot.get("pattern"))

        def load():
            params = {"collection": lot.get("slug"), "for_sale": "true", "sort": "price", "limit": 10}
            if lot.get("model"):
                params["model"] = lot["model"]
            if lot.get("backdrop"):
                params["backdrop"] = lot["backdrop"]
            if lot.get("pattern"):
                params["symbol"] = lot["pattern"]
            j = self._get("/v1/nfts", params)
            out = []
            for item in j.get("items") or []:
                if _venue(item) != "mrkt":
                    continue
                price = _f((item.get("listing") or {}).get("price"))
                if price > 0:
                    out.append({"serial": str(item.get("serial") or ""), "price": round(price, 2)})
            return out

        return self._cached(key, 60, load)

    def floor_for_lot(self, lot: dict) -> float | None:
        entries = self.fetch_floor_prices(lot)
        others = [e["price"] for e in entries if e["serial"] != str(lot.get("serial") or "")]
        return min(others) if others else None


# ---------------------------------------------------------------------------
# Бот
# ---------------------------------------------------------------------------

class MarketBot:
    def __init__(self, token: str, channel: str, get_db, state: dict):
        self.token = token
        self.channel = channel.lstrip("@").strip() or "VanormousProduction"
        self.get_db = get_db
        self.state = state
        self.client = MarketClient()
        self.offset = 0
        self.ui = {}
        self.last_mid = {}
        self.last_market_poll = 0.0

    # ---------- Telegram API ----------

    def _api(self, method: str, payload: dict | None = None, timeout: int = 20):
        try:
            data = json.dumps(payload or {}, ensure_ascii=False).encode("utf-8")
            req = urllib.request.Request(
                "https://api.telegram.org/bot" + self.token + "/" + method,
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

    def _delete(self, chat_id, mid):
        if chat_id and mid:
            self._api("deleteMessage", {"chat_id": str(chat_id), "message_id": mid})

    def remember_message(self, chat_id, mid):
        if chat_id and mid:
            self.last_mid[str(chat_id)] = mid

    def send(self, chat_id, text, kb=None, keep=False):
        key = str(chat_id)
        if not keep:
            prev = self.last_mid.get(key)
            if prev and self.edit(chat_id, prev, text, kb):
                return {"ok": True, "result": {"message_id": prev}}
            if prev:
                self._delete(chat_id, prev)
                self.last_mid.pop(key, None)
        payload = {"chat_id": key, "text": str(text)[:4096], "disable_web_page_preview": True}
        if kb:
            payload["reply_markup"] = kb
        res = self._api("sendMessage", payload)
        if res and res.get("ok"):
            mid = (res.get("result") or {}).get("message_id")
            if mid and not keep:
                self.remember_message(chat_id, mid)
            return res
        return None

    def send_photo(self, chat_id, photo_url, caption, kb=None):
        payload = {"chat_id": str(chat_id), "photo": photo_url, "caption": str(caption)[:1024]}
        if kb:
            payload["reply_markup"] = kb
        res = self._api("sendPhoto", payload)
        if res and res.get("ok"):
            return res
        return self.send(chat_id, caption, kb, keep=True)

    def edit(self, chat_id, mid, text, kb=None):
        if not chat_id or not mid:
            return False
        payload = {
            "chat_id": str(chat_id),
            "message_id": mid,
            "text": str(text)[:4096],
            "disable_web_page_preview": True,
            "reply_markup": kb or {"inline_keyboard": []},
        }
        res = self._api("editMessageText", payload)
        if res and res.get("ok"):
            return True
        desc = str((res or {}).get("description") or "").lower()
        return "message is not modified" in desc

    def panel(self, chat_id, mid, text, kb=None):
        key = str(chat_id)
        target = mid or self.last_mid.get(key)
        if mid and self.last_mid.get(key) and self.last_mid.get(key) != mid:
            self._delete(chat_id, self.last_mid.get(key))
        if target and self.edit(chat_id, target, text, kb):
            self.remember_message(chat_id, target)
            return
        if target:
            self._delete(chat_id, target)
            if self.last_mid.get(key) == target:
                self.last_mid.pop(key, None)
        self.send(chat_id, text, kb)

    def answer(self, cb_id, text="", alert=False):
        if not cb_id:
            return
        payload = {"callback_query_id": str(cb_id), "text": str(text)[:200] or " "}
        if alert:
            payload["show_alert"] = True
        self._api("answerCallbackQuery", payload)

    # ---------- БД ----------

    def _get_user(self, chat_id):
        db = self.get_db()
        row = db.execute("SELECT * FROM mb_users WHERE chat_id=?", (str(chat_id),)).fetchone()
        db.close()
        return row

    def _touch(self, chat_id, user):
        now = _now_iso()
        username = str((user or {}).get("username") or "")[:64]
        first = str((user or {}).get("first_name") or "")[:120]
        db = self.get_db()
        db.execute(
            "INSERT INTO mb_users (chat_id, username, first_name, notifications_enabled, subscribed, "
            "last_activity_at, filters_json, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(chat_id) DO UPDATE SET username=excluded.username, first_name=excluded.first_name, "
            "last_activity_at=excluded.last_activity_at, updated_at=excluded.updated_at",
            (str(chat_id), username, first, 0, 0, now, json.dumps(_default_filters(), ensure_ascii=False),
             now, now),
        )
        db.commit()
        row = db.execute("SELECT * FROM mb_users WHERE chat_id=?", (str(chat_id),)).fetchone()
        db.close()
        return row

    def _set_field(self, chat_id, field, value):
        if field not in ("notifications_enabled", "subscribed", "filters_json"):
            return
        db = self.get_db()
        db.execute(f"UPDATE mb_users SET {field}=?, updated_at=? WHERE chat_id=?",
                   (value, _now_iso(), str(chat_id)))
        db.commit()
        db.close()

    def _set_notifications(self, chat_id, enabled: bool):
        self._set_field(chat_id, "notifications_enabled", 1 if enabled else 0)

    def _set_subscribed(self, chat_id, subscribed: bool):
        self._set_field(chat_id, "subscribed", 1 if subscribed else 0)

    def _filters(self, row) -> dict:
        return _normalize_filters(row["filters_json"] if row is not None else "")

    def _save_filters(self, chat_id, filters: dict):
        self._set_field(chat_id, "filters_json", json.dumps(filters, ensure_ascii=False))

    # ---------- подписка ----------

    def _check_subscription(self, user_id):
        res = self._api("getChatMember", {"chat_id": "@" + self.channel, "user_id": int(user_id)}, timeout=15)
        if res is None or not res.get("ok"):
            self.state["last_error"] = "subscription_check_api_error"
            return None, "api"
        result = res.get("result") or {}
        status = str(result.get("status") or "")
        if status in ("creator", "administrator", "member"):
            return True, ""
        if status == "restricted" and result.get("is_member"):
            return True, ""
        return False, ""

    def _gate_view(self, note=""):
        text = (
            "🔐 Подписка на канал обязательна.\n\n"
            "1. Подпишитесь на канал @" + self.channel + ".\n"
            "2. Нажмите «Проверить подписку».\n\n"
            "После проверки откроется меню: включите уведомления и настройте фильтры."
        )
        if note:
            text += "\n\n" + note
        kb = {"inline_keyboard": [
            [{"text": "📢 Открыть канал", "url": "https://t.me/" + self.channel}],
            [{"text": "✅ Проверить подписку", "callback_data": "mb:subcheck"}],
            [{"text": "📖 Как работает бот", "callback_data": "mb:help_gate"}],
        ]}
        return text, kb

    def _render_gate(self, chat_id, mid=None, note=""):
        self.ui.pop(chat_id, None)
        text, kb = self._gate_view(note)
        self.panel(chat_id, mid, text, kb)

    def _welcome_view(self, user):
        name = str((user or {}).get("first_name") or "").strip()
        hello = ("✅ Подписка подтверждена" + (", " + name if name else "") + "!\n\n"
                 "Я присылаю новые лоты, которые выставляют на продажу на площадке MRKT.\n\n"
                 "Осталось включить уведомления и выбрать, что искать. Можно сразу открыть фильтры.")
        kb = {"inline_keyboard": [
            [{"text": "🔔 Включить уведомления", "callback_data": "mb:notif:on"}],
            [{"text": "⚙️ Фильтры", "callback_data": "mb:filters"}],
            [{"text": "📖 Как работает бот", "callback_data": "mb:help"}],
        ]}
        return hello, kb

    def _render_welcome(self, chat_id, user, mid=None):
        if mid:
            text, kb = self._welcome_view(user)
            self.panel(chat_id, mid, text, kb)
        else:
            text, kb = self._welcome_view(user)
            self.send(chat_id, text, kb)

    # ---------- экраны ----------

    def _main_view(self, row):
        f = self._filters(row)
        enabled = bool(int(row["notifications_enabled"] or 0))
        if enabled:
            status = "🟢 включены"
            if not _is_active(row):
                status = "💤 на паузе — напишите /menu"
        else:
            status = "🔴 выключены"
        lines = [
            "🎯 MRKT Radar — новые лоты",
            "",
            "Уведомления: " + status,
            "Фильтры: " + str(self._filters_count(f)) + " из 5 групп",
            "Сортировка: " + SORT_LABELS.get(f.get("sort"), SORT_LABELS["new"]),
        ]
        if enabled and not self._has_any_filter(f):
            lines += ["", "⚠️ Фильтры не выбраны — уведомления не придут. Откройте «⚙️ Фильтры»."]
        if not enabled:
            lines += ["", "🔔 Включите уведомления, чтобы получать подходящие лоты."]
        kb = {"inline_keyboard": [
            [{"text": ("🔕 Выключить уведомления" if enabled else "🔔 Включить уведомления"),
              "callback_data": "mb:notif:" + ("off" if enabled else "on")}],
            [{"text": "⚙️ Фильтры", "callback_data": "mb:filters"},
             {"text": "🔎 Подходящие сейчас", "callback_data": "mb:show"}],
            [{"text": "📖 Как работает бот", "callback_data": "mb:help"},
             {"text": "⭐ Поблагодарить", "callback_data": "mb:donate"}],
        ]}
        return "\n".join(lines), kb

    def _render_main(self, chat_id, row=None, mid=None):
        row = row or self._get_user(chat_id)
        if row is None:
            return
        text, kb = self._main_view(row)
        self.panel(chat_id, mid, text, kb)

    def _help_text(self):
        return (
            "📖 Как работает бот\n\n"
            "Я слежу за новыми лотами, которые выставляют на продажу на MRKT, и присылаю те, "
            "что подходят под ваши фильтры.\n\n"
            "Как начать:\n"
            "1. Подпишитесь на канал @" + self.channel + " и нажмите «Проверить подписку».\n"
            "2. Нажмите «🔔 Включить уведомления».\n"
            "3. Откройте «⚙️ Фильтры» и выберите коллекции, модели, фоны, узоры, максимальную цену "
            "или режим «Ниже флора».\n"
            "4. В фильтрах выберите сортировку для экрана «🔎 Подходящие сейчас».\n\n"
            "Фильтры:\n"
            "• коллекции, модели, фоны и узоры — можно отметить несколько значений; чтобы найти "
            "название, пришлите его сообщением в списке;\n"
            "• цена — только лоты не дороже выбранной суммы в TON;\n"
            "• «Ниже флора» — только лоты дешевле других таких же подарков.\n"
            "Лот должен подойти под ВСЕ выбранные условия.\n\n"
            "Что такое флор?\n"
            "Это минимальная цена, по которой сейчас продают такой же подарок с той же моделью, "
            "фоном и узором на MRKT.\n\n"
            "Почему нет уведомлений?\n"
            "• уведомления выключены или не выбран ни один фильтр;\n"
            "• фильтры слишком строгие;\n"
            "• вы давно не заходили — написано ниже.\n\n" + HELP_EXTRA + "\n\n"
            "Команды: /menu — главное меню, /stop — выключить уведомления, /start — начать заново."
        )

    def _render_help(self, chat_id, mid=None):
        kb = {"inline_keyboard": [
            [{"text": "⬅️ В меню", "callback_data": "mb:menu"}],
        ]}
        self.panel(chat_id, mid, self._help_text(), kb)

    def _donate_view(self):
        text = (
            "⭐ Поддержать проект\n\n"
            "Бот бесплатный. Если он помогает вам находить подарки, можно отправить немного "
            "звёзд Telegram или TON — это пойдёт на работу бота и сервера.\n\n"
            "Сейчас раздел работает как интерфейс: оплата ещё не подключена, нажатие на сумму "
            "ничего не спишет и никуда не отправит."
        )
        kb = {"inline_keyboard": [
            [{"text": "⭐ 10", "callback_data": "mb:don:stars:10"},
             {"text": "⭐ 50", "callback_data": "mb:don:stars:50"}],
            [{"text": "⭐ 100", "callback_data": "mb:don:stars:100"},
             {"text": "⭐ 500", "callback_data": "mb:don:stars:500"}],
            [{"text": "✏️ Своя сумма в звёздах", "callback_data": "mb:don:stars_custom"}],
            [{"text": "💎 0.5 TON", "callback_data": "mb:don:ton:0.5"},
             {"text": "💎 1 TON", "callback_data": "mb:don:ton:1"}],
            [{"text": "💎 2 TON", "callback_data": "mb:don:ton:2"},
             {"text": "💎 5 TON", "callback_data": "mb:don:ton:5"}],
            [{"text": "✏️ Своя сумма в TON", "callback_data": "mb:don:ton_custom"}],
            [{"text": "⬅️ Назад", "callback_data": "mb:menu"}],
        ]}
        return text, kb

    def _render_donate(self, chat_id, mid=None):
        text, kb = self._donate_view()
        self.panel(chat_id, mid, text, kb)

    # ---------- фильтры ----------

    def _selected_keys(self, f, cat):
        if cat == "col":
            return [c["slug"] for c in f.get("collections") or []]
        return list(f.get(CATEGORIES[cat]["list_key"]) or [])

    def _filters_count(self, f):
        count = 0
        for key in ("collections", "models", "backdrops", "patterns"):
            if f.get(key):
                count += 1
        if f.get("max_price") is not None:
            count += 1
        return count

    def _has_any_filter(self, f):
        return self._filters_count(f) > 0 or bool(f.get("below_floor"))

    def _group_label(self, f, cat):
        n = len(self._selected_keys(f, cat))
        return ("любые" if n == 0 else str(n))

    def _filters_view(self, row):
        f = self._filters(row)
        price_text = "любая" if f.get("max_price") is None else ("≤ " + _fmt_price(f["max_price"]))
        text = [
            "⚙️ Фильтры",
            "",
            "Выбрано групп: " + str(self._filters_count(f)) + " из 5",
            "Лот должен подойти под все отмеченные условия. «Любые» — без ограничений.",
            "Чтобы найти название коллекции/модели/фона/узора, отправьте его сообщением в списке.",
            "",
            "🔀 Сортировка: " + SORT_LABELS.get(f.get("sort"), SORT_LABELS["new"]),
        ]
        if not self._has_any_filter(f):
            text += ["", "Пока не выбран ни один фильтр — уведомления приходить не будут."]
        kb = {"inline_keyboard": [
            [{"text": "🎁 Коллекции: " + self._group_label(f, "col"), "callback_data": "mb:pick:col:0"},
             {"text": "🧩 Модели: " + self._group_label(f, "mod"), "callback_data": "mb:pick:mod:0"}],
            [{"text": "🎨 Фоны: " + self._group_label(f, "bg"), "callback_data": "mb:pick:bg:0"},
             {"text": "✨ Узоры: " + self._group_label(f, "pat"), "callback_data": "mb:pick:pat:0"}],
            [{"text": "💰 Цена: " + price_text, "callback_data": "mb:price"}],
            [{"text": "📉 Ниже флора: " + ("вкл" if f.get("below_floor") else "выкл"), "callback_data": "mb:floor"}],
            [{"text": "🔀 Сортировка", "callback_data": "mb:sort"}],
            [{"text": "🧹 Сбросить фильтры", "callback_data": "mb:reset"}],
            [{"text": "✅ Готово", "callback_data": "mb:menu"}],
        ]}
        return "\n".join(text), kb

    def _render_filters(self, chat_id, mid=None):
        row = self._get_user(chat_id)
        if row is None:
            self._render_gate(chat_id, mid=mid)
            return
        text, kb = self._filters_view(row)
        self.panel(chat_id, mid, text, kb)

    def _render_sort(self, chat_id, mid=None):
        row = self._get_user(chat_id)
        f = self._filters(row)
        current = f.get("sort") or "new"
        rows = []
        for key, label in SORT_OPTIONS:
            mark = "✅ " if key == current else "▫️ "
            rows.append([{"text": mark + label, "callback_data": "mb:setsort:" + key}])
        rows.append([{"text": "⬅️ К фильтрам", "callback_data": "mb:filters"}])
        text = ("🔀 Сортировка\n\n"
                "Выберите порядок лотов на экране «🔎 Подходящие сейчас»:\n"
                "• новые — сначала недавно выставленные;\n"
                "• дешёвые/дорогие — по цене;\n"
                "• сильнее ниже флора — где больше разница с минимальной ценой аналога.")
        self.panel(chat_id, mid, text, {"inline_keyboard": rows})

    def _load_picker_items(self, chat_id, cat):
        cfg = CATEGORIES[cat]
        if cfg["kind"] == "collection":
            try:
                catalog = self.client.fetch_collections()
            except Exception as exc:
                self.state["last_error"] = "catalog:" + type(exc).__name__
                return None, "Не удалось загрузить список коллекций. Попробуйте позже."
            items = [{"key": c["slug"], "label": c["name"]} for c in catalog]
            return items, ""
        row = self._get_user(chat_id)
        f = self._filters(row)
        slugs = [c["slug"] for c in f.get("collections") or []]
        if not slugs:
            return None, "no_collections"
        try:
            opts = self.client.fetch_collection_options(slugs)
        except Exception as exc:
            self.state["last_error"] = "options:" + type(exc).__name__
            return None, "Не удалось загрузить список. Попробуйте позже."
        key_map = {"mod": "models", "bg": "backdrops", "pat": "patterns"}
        items = [{"key": name, "label": name} for name in opts.get(key_map[cat]) or []]
        return items, ""

    def _render_picker(self, chat_id, mid=None, page=None):
        ui = self.ui.get(chat_id) or {}
        cat = ui.get("cat")
        if cat not in CATEGORIES:
            self._render_filters(chat_id, mid=mid)
            return
        items = ui.get("items") or []
        try:
            page = int(page if page is not None else ui.get("page", 0))
        except Exception:
            page = 0
        pages = max(1, (len(items) + PAGE_SIZE - 1) // PAGE_SIZE)
        page = max(0, min(page, pages - 1))
        ui["page"] = page
        self.ui[chat_id] = ui
        row = self._get_user(chat_id)
        f = self._filters(row)
        selected = set(self._selected_keys(f, cat))
        cfg = CATEGORIES[cat]
        rows = []
        start = page * PAGE_SIZE
        for idx in range(start, min(len(items), start + PAGE_SIZE)):
            item = items[idx]
            mark = "✅ " if item["key"] in selected else "▫️ "
            label = (item["label"] or item["key"])[:45]
            rows.append([{"text": mark + label, "callback_data": f"mb:tog:{cat}:{idx}:{page}"}])
        nav = []
        if pages > 1:
            if page > 0:
                nav.append({"text": "⬅️", "callback_data": f"mb:pg:{page - 1}"})
            nav.append({"text": f"{page + 1}/{pages}", "callback_data": "mb:noop"})
            if page + 1 < pages:
                nav.append({"text": "➡️", "callback_data": f"mb:pg:{page + 1}"})
            rows.append(nav)
        rows.append([{"text": "🧹 Очистить", "callback_data": "mb:clr:" + cat},
                     {"text": "⬅️ К фильтрам", "callback_data": "mb:filters"}])
        text = (cfg["emoji"] + " " + cfg["title"] + " — отмечено: " + str(len(selected)) + "\n\n"
                "Нажмите на пункт, чтобы отметить или снять. Можно выбрать несколько.\n"
                "Чтобы найти название, пришлите его сообщением.")
        if not items:
            text += "\n\nНичего не найдено."
        self.panel(chat_id, mid, text[:4096], {"inline_keyboard": rows})

    def _open_picker(self, chat_id, cat, page=0, mid=None):
        items, err = self._load_picker_items(chat_id, cat)
        if items is None:
            if err == "no_collections":
                text = ("Сначала выберите хотя бы одну коллекцию — модели, фоны и узоры "
                        "берутся из отмеченных коллекций.")
                kb = {"inline_keyboard": [
                    [{"text": "🎁 Выбрать коллекции", "callback_data": "mb:pick:col:0"}],
                    [{"text": "⬅️ К фильтрам", "callback_data": "mb:filters"}],
                ]}
            else:
                text = err + "\n\n" + ("Проверьте позже или вернитесь в фильтры.")
                kb = {"inline_keyboard": [[{"text": "⬅️ К фильтрам", "callback_data": "mb:filters"}]]}
            self.ui.pop(chat_id, None)
            self.panel(chat_id, mid, text, kb)
            return
        self.ui[chat_id] = {"cat": cat, "items": items, "page": 0, "step": CATEGORIES[cat]["search_step"]}
        self._render_picker(chat_id, mid=mid, page=page)

    def _do_search(self, chat_id, cat, query):
        items, err = self._load_picker_items(chat_id, cat)
        if items is None:
            if err == "no_collections":
                self.send(chat_id, "Сначала выберите хотя бы одну коллекцию — модели, фоны и узоры "
                                   "берутся из отмеченных коллекций.",
                          {"inline_keyboard": [
                              [{"text": "🎁 Выбрать коллекции", "callback_data": "mb:pick:col:0"}],
                              [{"text": "⬅️ К фильтрам", "callback_data": "mb:filters"}],
                          ]})
            else:
                self.send(chat_id, err)
            return
        q = (query or "").casefold().strip()
        matched = [it for it in items if q in (it["label"] or "").casefold() or q in (it["key"] or "").casefold()]
        self.ui[chat_id] = {"cat": cat, "items": matched, "page": 0,
                            "step": CATEGORIES[cat]["search_step"]}
        self._render_picker(chat_id, mid=None, page=0)

    # ---------- подходящие сейчас ----------

    def _matches_filters(self, lot, f):
        cols = [c["slug"] for c in f.get("collections") or []]
        if cols and lot.get("slug") not in cols:
            return False
        if f.get("models") and lot.get("model") not in f["models"]:
            return False
        if f.get("backdrops") and lot.get("backdrop") not in f["backdrops"]:
            return False
        if f.get("patterns") and lot.get("pattern") not in f["patterns"]:
            return False
        if f.get("max_price") is not None:
            try:
                if float(lot.get("price") or 0) > float(f["max_price"]) + 1e-9:
                    return False
            except Exception:
                return False
        return True

    def _safe_floor(self, lot):
        try:
            return self.client.floor_for_lot(lot)
        except Exception as exc:
            self.state["last_error"] = "floor:" + type(exc).__name__
            return None

    def _render_matches(self, chat_id, mid=None):
        row = self._get_user(chat_id)
        f = self._filters(row)
        if not self._has_any_filter(f):
            text = "Сначала выберите хотя бы один фильтр — иначе показывать нечего."
            kb = {"inline_keyboard": [
                [{"text": "⚙️ Настроить фильтры", "callback_data": "mb:filters"}],
                [{"text": "🏠 В меню", "callback_data": "mb:menu"}],
            ]}
            self.panel(chat_id, mid, text, kb)
            return
        try:
            lots = self.client.fetch_recent_mrkt()
        except Exception as exc:
            self.state["last_error"] = "recent:" + type(exc).__name__
            self.panel(chat_id, mid, "Не удалось получить лоты MRKT. Попробуйте позже.",
                       {"inline_keyboard": [[{"text": "🔄 Обновить", "callback_data": "mb:show"}],
                                            [{"text": "🏠 В меню", "callback_data": "mb:menu"}]]})
            return
        sort = f.get("sort") or "new"
        matched = []
        for lot in lots:
            if not self._matches_filters(lot, f):
                continue
            floor = None
            discount = 0.0
            if f.get("below_floor") or sort == "discount":
                floor = self._safe_floor(lot)
                if floor and floor > 0 and lot["price"] < floor:
                    discount = round((floor - lot["price"]) / floor * 100.0, 1)
                if f.get("below_floor") and not (floor and lot["price"] < floor):
                    continue
            matched.append({"lot": lot, "floor": floor, "discount": discount})
        if sort == "price_asc":
            matched.sort(key=lambda x: x["lot"]["price"])
        elif sort == "price_desc":
            matched.sort(key=lambda x: -x["lot"]["price"])
        elif sort == "discount":
            matched.sort(key=lambda x: -x["discount"])
        total = len(matched)
        shown = matched[:6]
        lines = [
            "🔎 Подходящие лоты MRKT сейчас",
            "Сортировка: " + SORT_LABELS.get(sort, SORT_LABELS["new"]),
            "Найдено: " + str(total) + (" (показаны первые " + str(len(shown)) + ")" if total > len(shown) else ""),
            "",
        ]
        url_buttons = []
        if not shown:
            lines.append("Сейчас подходящих лотов нет. Загляните позже или ослабьте фильтры.")
        for idx, m in enumerate(shown, 1):
            lot = m["lot"]
            attrs = []
            if lot.get("model"):
                attrs.append("Модель: " + lot["model"])
            if lot.get("backdrop"):
                attrs.append("Фон: " + lot["backdrop"])
            if lot.get("pattern"):
                attrs.append("Узор: " + lot["pattern"])
            line = f"{idx}. {lot['title']} — {_fmt_price(lot['price'])}"
            if m["discount"] > 0:
                line += f" (ниже флора на {_fmt_pct(m['discount'])})"
            lines.append(line)
            if attrs:
                lines.append("   " + " · ".join(attrs))
            if lot.get("url") and len(url_buttons) < 4:
                url_buttons.append({"text": "🛒 Лот " + str(idx), "url": lot["url"]})
        rows = []
        for i in range(0, len(url_buttons), 2):
            rows.append(url_buttons[i:i + 2])
        rows.append([{"text": "🔄 Обновить", "callback_data": "mb:show"},
                     {"text": "⚙️ Фильтры", "callback_data": "mb:filters"}])
        rows.append([{"text": "🏠 В меню", "callback_data": "mb:menu"}])
        self.panel(chat_id, mid, "\n".join(lines)[:4096], {"inline_keyboard": rows})

    # ---------- обработка сообщений ----------

    def _handle_message(self, msg):
        chat = msg.get("chat") or {}
        chat_id = str(chat.get("id") or "")
        if not chat_id or chat.get("type") != "private":
            return
        user = msg.get("from") or {}
        text = (msg.get("text") or "").strip()
        cmd = text.split()[0].split("@")[0].lower() if text.startswith("/") else ""
        row = self._touch(chat_id, user)

        if cmd == "/chatid":
            self.send(chat_id, "Ваш chat_id: " + chat_id)
            return
        if cmd in ("/start", "/menu"):
            self.ui.pop(chat_id, None)
            ok, _err = self._check_subscription(chat_id)
            if ok is True:
                self._set_subscribed(chat_id, 1)
                row = self._get_user(chat_id)
                if cmd == "/start" and not int(row["notifications_enabled"] or 0):
                    self._render_welcome(chat_id, user, mid=None)
                else:
                    self._render_main(chat_id, row, mid=None)
            else:
                self._set_subscribed(chat_id, 0)
                note = ("" if ok is False else
                        "Не удалось проверить подписку. Убедитесь, что бот добавлен администратором "
                        "в канал, и нажмите «Проверить подписку» ещё раз.")
                if ok is not False:
                    self.state["last_error"] = "subscription_check_failed"
                self._render_gate(chat_id, mid=None, note=note)
            return
        if cmd == "/stop":
            self._set_notifications(chat_id, False)
            row = self._get_user(chat_id)
            self.ui.pop(chat_id, None)
            if int(row["subscribed"] or 0) != 1:
                self._render_gate(chat_id)
                return
            self.send(chat_id, "🔕 Уведомления выключены.\nВключить снова можно кнопкой ниже или командой /menu.",
                      {"inline_keyboard": [[{"text": "🔔 Включить уведомления", "callback_data": "mb:notif:on"}],
                                           [{"text": "🏠 В меню", "callback_data": "mb:menu"}]]})
            return
        if cmd in ("/help", "/start_help"):
            if int(row["subscribed"] or 0) != 1:
                self._render_gate(chat_id)
                return
            self.ui.pop(chat_id, None)
            self._render_help(chat_id, mid=None)
            return
        if cmd == "/cancel":
            self.ui.pop(chat_id, None)
            if int(row["subscribed"] or 0) != 1:
                self._render_gate(chat_id)
                return
            self._render_main(chat_id, row, mid=None)
            return
        if cmd:
            self.send(chat_id, "Неизвестная команда. Доступно: /menu — меню, /stop — выключить "
                               "уведомления, /help — как работает бот.")
            return

        if int(row["subscribed"] or 0) != 1:
            self._render_gate(chat_id)
            return

        ui = self.ui.get(chat_id) or {}
        step = ui.get("step")

        if step in SEARCH_STEPS:
            cat = SEARCH_STEPS[step]
            if not text:
                self.send(chat_id, "Пришлите название текстом.")
                return
            self._do_search(chat_id, cat, text)
            return

        if step == "price":
            if not text:
                self.send(chat_id, "Введите число, например 15 или 15.5 (или 0, чтобы убрать ограничение).")
                return
            raw = text.replace(",", ".").strip()
            if raw.lower() in ("нет", "любая", "без", "сброс", "-", "0"):
                val = None
            else:
                try:
                    val = round(float(raw), 2)
                    if val <= 0:
                        val = None
                except Exception:
                    self.send(chat_id, "Не понял цену. Введите число в TON, например 15 или 15.5.")
                    return
            row = self._get_user(chat_id)
            f = self._filters(row)
            f["max_price"] = val
            self._save_filters(chat_id, f)
            self.ui.pop(chat_id, None)
            self._render_filters(chat_id, mid=None)
            return

        if step in ("don_stars", "don_ton"):
            self.ui.pop(chat_id, None)
            unit = "звёзд" if step == "don_stars" else "TON"
            self.send(chat_id, "Спасибо! Вы указали " + text[:40] + " " + unit + ".\n\n"
                               "Оплата пока не подключена — это только интерфейс, ничего не списано.",
                      {"inline_keyboard": [[{"text": "⬅️ К поддержке", "callback_data": "mb:donate"}],
                                           [{"text": "🏠 В меню", "callback_data": "mb:menu"}]]})
            return

        if not text:
            self.send(chat_id, "Пришлите текстовое сообщение или выберите кнопку в меню.",
                      {"inline_keyboard": [[{"text": "🏠 В меню", "callback_data": "mb:menu"}]]})
            return
        self.send(chat_id, "Не понял сообщение. Откройте меню и выберите действие командой /menu.",
                  {"inline_keyboard": [[{"text": "🏠 В меню", "callback_data": "mb:menu"}]]})

    # ---------- обработка кнопок ----------

    def _handle_callback(self, cb):
        cb_id = cb.get("id")
        data = str(cb.get("data") or "")
        msg = cb.get("message") or {}
        chat = msg.get("chat") or {}
        chat_id = str(chat.get("id") or "")
        mid = msg.get("message_id")
        user = cb.get("from") or {}
        if not chat_id or not data.startswith("mb:"):
            self.answer(cb_id)
            return
        if mid:
            self.remember_message(chat_id, mid)
        parts = data.split(":")
        action = parts[1] if len(parts) > 1 else ""
        row = self._touch(chat_id, user)

        if action == "help_gate":
            self.ui.pop(chat_id, None)
            self.answer(cb_id)
            self.panel(chat_id, mid, self._help_text(),
                       {"inline_keyboard": [[{"text": "⬅️ Назад", "callback_data": "mb:subcheck"}]]})
            return

        if action == "subcheck":
            ok, _err = self._check_subscription(chat_id)
            if ok is True:
                self._set_subscribed(chat_id, 1)
                row = self._get_user(chat_id)
                self.answer(cb_id, "Подписка подтверждена ✅")
                if int(row["notifications_enabled"] or 0):
                    self._render_main(chat_id, row, mid=mid)
                else:
                    self._render_welcome(chat_id, user, mid=mid)
            else:
                self._set_subscribed(chat_id, 0)
                if ok is None:
                    self.state["last_error"] = "subscription_check_failed"
                self.answer(cb_id, "Подписка пока не найдена" if ok is False else
                            "Не удалось проверить подписку, попробуйте позже")
                note = ("" if ok is False else
                        "Не удалось проверить подписку. Убедитесь, что бот добавлен администратором "
                        "в канал, и попробуйте ещё раз.")
                self._render_gate(chat_id, mid=mid, note=note)
            return

        if int(row["subscribed"] or 0) != 1:
            self.answer(cb_id, "Сначала подпишитесь на канал")
            self._render_gate(chat_id, mid=mid)
            return

        if action == "noop":
            self.answer(cb_id)
            return
        if action == "menu":
            self.ui.pop(chat_id, None)
            self._render_main(chat_id, row, mid=mid)
            self.answer(cb_id)
            return
        if action == "help":
            self.ui.pop(chat_id, None)
            self._render_help(chat_id, mid=mid)
            self.answer(cb_id)
            return
        if action == "donate":
            self.ui.pop(chat_id, None)
            self._render_donate(chat_id, mid=mid)
            self.answer(cb_id)
            return
        if action == "don":
            kind = parts[2] if len(parts) > 2 else ""
            if kind in ("stars", "ton"):
                self.answer(cb_id, "Оплата пока не подключена — это только интерфейс. Ничего не списано.",
                            alert=True)
            elif kind in ("stars_custom", "ton_custom"):
                unit = "звёзд" if kind == "stars_custom" else "TON"
                self.ui[chat_id] = {"step": "don_" + ("stars" if kind == "stars_custom" else "ton")}
                self.answer(cb_id)
                self.send(chat_id, "Введите сумму в " + unit + " одним числом (оплата пока не подключена):",
                          {"inline_keyboard": [[{"text": "⬅️ Назад", "callback_data": "mb:donate"}]]})
            else:
                self.answer(cb_id)
            return
        if action == "notif":
            mode = parts[2] if len(parts) > 2 else ""
            enabled = (mode == "on")
            self._set_notifications(chat_id, enabled)
            row = self._get_user(chat_id)
            self.answer(cb_id, "Уведомления включены ✅" if enabled else "Уведомления выключены")
            self._render_main(chat_id, row, mid=mid)
            return
        if action == "filters":
            self.ui.pop(chat_id, None)
            self._render_filters(chat_id, mid=mid)
            self.answer(cb_id)
            return
        if action == "floor":
            f = self._filters(row)
            f["below_floor"] = not bool(f.get("below_floor"))
            self._save_filters(chat_id, f)
            self._render_filters(chat_id, mid=mid)
            self.answer(cb_id, "Ниже флора: " + ("вкл" if f["below_floor"] else "выкл"))
            return
        if action == "price":
            self.ui[chat_id] = {"step": "price"}
            text = ("💰 Максимальная цена\n\n"
                    "Введите сумму в TON — бот будет присылать лоты не дороже этой цены.\n"
                    "Чтобы убрать ограничение, отправьте 0.")
            self.panel(chat_id, mid, text,
                       {"inline_keyboard": [[{"text": "⬅️ К фильтрам", "callback_data": "mb:filters"}]]})
            self.answer(cb_id)
            return
        if action == "reset":
            self._save_filters(chat_id, _default_filters())
            self.ui.pop(chat_id, None)
            self._render_filters(chat_id, mid=mid)
            self.answer(cb_id, "Фильтры сброшены")
            return
        if action == "sort":
            self._render_sort(chat_id, mid=mid)
            self.answer(cb_id)
            return
        if action == "setsort":
            key = parts[2] if len(parts) > 2 else ""
            if key not in SORT_LABELS:
                self.answer(cb_id)
                return
            f = self._filters(row)
            f["sort"] = key
            self._save_filters(chat_id, f)
            self._render_filters(chat_id, mid=mid)
            self.answer(cb_id, "Сортировка: " + SORT_LABELS[key])
            return
        if action == "pick":
            cat = parts[2] if len(parts) > 2 else ""
            try:
                page = int(parts[3]) if len(parts) > 3 else 0
            except Exception:
                page = 0
            if cat not in CATEGORIES:
                self.answer(cb_id)
                return
            self._open_picker(chat_id, cat, page=page, mid=mid)
            self.answer(cb_id)
            return
        if action == "pg":
            try:
                page = int(parts[2]) if len(parts) > 2 else 0
            except Exception:
                page = 0
            if not self.ui.get(chat_id) or self.ui[chat_id].get("cat") not in CATEGORIES:
                self.answer(cb_id, "Список устарел — откройте фильтр заново")
                self._render_filters(chat_id, mid=mid)
                return
            self._render_picker(chat_id, mid=mid, page=page)
            self.answer(cb_id)
            return
        if action == "tog":
            cat = parts[2] if len(parts) > 2 else ""
            try:
                idx = int(parts[3]) if len(parts) > 3 else -1
                page = int(parts[4]) if len(parts) > 4 else 0
            except Exception:
                self.answer(cb_id)
                return
            ui = self.ui.get(chat_id) or {}
            items = ui.get("items") or []
            if cat not in CATEGORIES or ui.get("cat") != cat or idx < 0 or idx >= len(items):
                self.answer(cb_id, "Список устарел — откройте фильтр заново")
                self._render_filters(chat_id, mid=mid)
                return
            item = items[idx]
            f = self._filters(row)
            added = False
            if cat == "col":
                slug = item["key"]
                cur = f["collections"]
                found = False
                for c in cur:
                    if c.get("slug") == slug:
                        cur.remove(c)
                        found = True
                        break
                if not found:
                    cur.append({"slug": slug, "name": item.get("label") or slug})
                    added = True
            else:
                lk = CATEGORIES[cat]["list_key"]
                key = item["key"]
                cur = f[lk]
                if key in cur:
                    cur.remove(key)
                else:
                    cur.append(key)
                    added = True
            self._save_filters(chat_id, f)
            self._render_picker(chat_id, mid=mid, page=page)
            self.answer(cb_id, "Отмечено" if added else "Снято")
            return
        if action == "clr":
            cat = parts[2] if len(parts) > 2 else ""
            if cat not in CATEGORIES:
                self.answer(cb_id)
                return
            f = self._filters(row)
            f[CATEGORIES[cat]["list_key"]] = []
            self._save_filters(chat_id, f)
            if self.ui.get(chat_id) and self.ui[chat_id].get("cat") == cat:
                self._render_picker(chat_id, mid=mid, page=0)
            else:
                self._render_filters(chat_id, mid=mid)
            self.answer(cb_id, "Очищено")
            return
        if action == "show":
            self._render_matches(chat_id, mid=mid)
            self.answer(cb_id)
            return
        self.answer(cb_id, "Неизвестное действие")

    def handle_update(self, upd):
        try:
            if cb := upd.get("callback_query"):
                self._handle_callback(cb)
                return
            msg = upd.get("message")
            if msg:
                self._handle_message(msg)
        except Exception as exc:
            self.state["last_error"] = "handler:" + type(exc).__name__

    # ---------- рассылка новых лотов ----------

    def _notify_lot(self, chat_id, lot, floor=None, discount=0.0):
        attrs = []
        if lot.get("model"):
            attrs.append("Модель: " + lot["model"])
        if lot.get("backdrop"):
            attrs.append("Фон: " + lot["backdrop"])
        if lot.get("pattern"):
            attrs.append("Узор: " + lot["pattern"])
        lines = [
            "🎁 Новый лот на MRKT",
            lot["title"],
        ]
        if attrs:
            lines.append(" · ".join(attrs))
        lines.append("💰 Цена: " + _fmt_price(lot["price"]))
        if discount > 0:
            lines.append("📉 Ниже флора на " + _fmt_pct(discount))
        caption = "\n".join(lines)[:1024]
        kb = None
        if lot.get("url"):
            kb = {"inline_keyboard": [[{"text": "🛒 Открыть на MRKT", "url": lot["url"]}]]}
        if lot.get("image"):
            self.send_photo(chat_id, lot["image"], caption, kb)
        else:
            self.send(chat_id, caption, kb, keep=True)

    def process_market(self):
        lots = self.client.fetch_recent_mrkt()
        self.state["last_market_ok_at"] = time.time()
        self.state["last_mrkt_count"] = len(lots)
        self.state["market_error"] = ""
        now_iso = _now_iso()
        now_utc = _dt.datetime.now(_dt.timezone.utc)
        cutoff = (now_utc - _dt.timedelta(seconds=SEEN_TTL_SEC)).isoformat(timespec="seconds")
        db = self.get_db()
        try:
            row = db.execute("SELECT COUNT(*) AS n FROM mb_seen").fetchone()
            total_seen = int(row["n"] or 0) if row else 0
        except Exception:
            total_seen = 0
        if total_seen == 0:
            # первый запуск: запоминаем текущие лоты без рассылки, чтобы не спамить старым
            for lot in lots:
                db.execute(
                    "INSERT INTO mb_seen (lot_key, first_seen_at, last_seen_at, payload) VALUES (?,?,?,?) "
                    "ON CONFLICT(lot_key) DO UPDATE SET last_seen_at=excluded.last_seen_at",
                    (lot["key"], now_iso, now_iso,
                     json.dumps({"title": lot["title"], "price": lot["price"]}, ensure_ascii=False)),
                )
            db.commit()
            db.close()
            self.state["baseline_at"] = time.time()
            self.state["last_new_count"] = 0
            self.state["last_notified"] = 0
            return
        seen_rows = db.execute("SELECT lot_key FROM mb_seen").fetchall()
        seen = {r["lot_key"] for r in seen_rows}
        new_lots = [lot for lot in lots if lot["key"] not in seen]
        self.state["last_new_count"] = len(new_lots)
        for lot in lots:
            db.execute(
                "INSERT INTO mb_seen (lot_key, first_seen_at, last_seen_at, payload) VALUES (?,?,?,?) "
                "ON CONFLICT(lot_key) DO UPDATE SET last_seen_at=excluded.last_seen_at",
                (lot["key"], now_iso, now_iso,
                 json.dumps({"title": lot["title"], "price": lot["price"]}, ensure_ascii=False)),
            )
        db.execute("DELETE FROM mb_seen WHERE last_seen_at < ?", (cutoff,))
        users = db.execute(
            "SELECT * FROM mb_users WHERE notifications_enabled=1 AND subscribed=1").fetchall()
        db.commit()
        db.close()
        if not new_lots:
            self.state["last_notified"] = 0
            return
        notified = 0
        for lot in new_lots:
            for urow in users:
                f = self._filters(urow)
                if not self._has_any_filter(f):
                    continue
                if not _is_active(urow):
                    continue
                if not self._matches_filters(lot, f):
                    continue
                floor, discount = None, 0.0
                if f.get("below_floor"):
                    floor = self._safe_floor(lot)
                    if not (floor and floor > 0 and lot["price"] < floor):
                        continue
                    discount = round((floor - lot["price"]) / floor * 100.0, 1)
                self._notify_lot(str(urow["chat_id"]), lot, floor, discount)
                notified += 1
        self.state["last_notified"] = notified
        self.state["last_new_at"] = time.time()

    # ---------- основной цикл ----------

    def _sync_error(self):
        self.state["last_error"] = self.state.get("market_error") or self.state.get("telegram_error") or ""

    @staticmethod
    def _exc_label(exc, prefix):
        code = getattr(exc, "code", None)
        if code:
            return prefix + ":http_" + str(code)
        return prefix + ":" + type(exc).__name__

    def run(self):
        self.state["stage"] = "connecting"
        self.state.setdefault("telegram_error", "")
        self.state.setdefault("market_error", "")
        self.state.setdefault("last_market_ok_at", 0.0)
        self.state.setdefault("last_mrkt_count", 0)
        self.state.setdefault("last_new_count", 0)
        self.state.setdefault("last_notified", 0)
        self.state["telegram_error"] = ""
        self.state["last_error"] = ""
        me = self._api("getMe", {}, timeout=15)
        if not me or not me.get("ok"):
            self.state["last_error"] = "token_invalid" if me is not None else "telegram_unreachable"
            return 1
        info = me.get("result") or {}
        self.state["username"] = str(info.get("username") or "")
        self.state["stage"] = "polling"
        self.state["running"] = True
        while True:
            try:
                res = self._api("getUpdates", {
                    "timeout": 5,
                    "offset": self.offset,
                    "allowed_updates": ["message", "callback_query"],
                }, timeout=15)
                if res and res.get("ok"):
                    self.state["last_ok_at"] = time.time()
                    self.state["telegram_error"] = ""
                    self._sync_error()
                    for upd in res.get("result") or []:
                        try:
                            self.offset = max(self.offset, int(upd.get("update_id") or 0) + 1)
                        except Exception:
                            pass
                        self.handle_update(upd)
                elif res is not None:
                    self.state["telegram_error"] = "api:" + str(res.get("description") or "")[:80]
                    self._sync_error()
                    time.sleep(2)
                else:
                    self.state["telegram_error"] = "network"
                    self._sync_error()
                    time.sleep(2)
                now = time.time()
                if now - self.last_market_poll >= POLL_SEC:
                    self.last_market_poll = now
                    try:
                        self.process_market()
                        self._sync_error()
                    except Exception as exc:
                        self.state["market_error"] = self._exc_label(exc, "market")
                        self._sync_error()
                    try:
                        db = self.get_db()
                        row = db.execute("SELECT COUNT(*) AS n FROM mb_users").fetchone()
                        db.close()
                        self.state["users_count"] = int(row["n"] or 0) if row else 0
                    except Exception:
                        pass
            except Exception as exc:
                self.state["telegram_error"] = self._exc_label(exc, "poll")
                self._sync_error()
                time.sleep(2)
        return 0


def ensure_tables(get_db):
    db = get_db()
    db.execute("""
        CREATE TABLE IF NOT EXISTS mb_users (
            chat_id TEXT PRIMARY KEY,
            username TEXT,
            first_name TEXT,
            notifications_enabled INTEGER DEFAULT 0,
            subscribed INTEGER DEFAULT 0,
            last_activity_at TEXT,
            filters_json TEXT,
            created_at TEXT,
            updated_at TEXT
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS mb_seen (
            lot_key TEXT PRIMARY KEY,
            first_seen_at TEXT,
            last_seen_at TEXT,
            payload TEXT
        )
    """)
    db.commit()
    db.close()


def run_bot(token: str, channel: str, get_db, state: dict) -> int:
    ensure_tables(get_db)
    bot = MarketBot(token, channel, get_db, state)
    try:
        rc = bot.run()
        state["stage"] = "stopped"
        return rc
    finally:
        state["running"] = False
