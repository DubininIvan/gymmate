import json
import os
import sqlite3
from datetime import datetime

from flask import Flask, g, jsonify, request, send_from_directory
from werkzeug.exceptions import HTTPException

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.environ.get("DATA_DIR") or os.path.join(BASE_DIR, "data")
os.makedirs(DATA_DIR, exist_ok=True)
DB_PATH = os.path.join(DATA_DIR, "gym.db")
STATIC_DIR = os.path.join(BASE_DIR, "static")

app = Flask(__name__, static_folder=None)


def get_db():
    if "db" not in g:
        g.db = sqlite3.connect(DB_PATH)
        g.db.row_factory = sqlite3.Row
        g.db.execute("PRAGMA journal_mode=WAL")
    return g.db


@app.teardown_appcontext
def close_db(_exc):
    db = g.pop("db", None)
    if db is not None:
        db.close()


SCHEMA = """
CREATE TABLE IF NOT EXISTS profiles (
    user_id TEXT PRIMARY KEY,
    sex TEXT, age REAL, height REAL, weight REAL,
    activity REAL, goal TEXT, budget REAL,
    updated_at TEXT
);
CREATE TABLE IF NOT EXISTS users (
    user_id TEXT PRIMARY KEY,
    code TEXT NOT NULL,
    created_at TEXT,
    code_updated_at TEXT
);
CREATE TABLE IF NOT EXISTS login_attempts (
    user_id TEXT NOT NULL,
    ts REAL NOT NULL,
    ok INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS exercises (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE,
    group_name TEXT NOT NULL,
    is_custom INTEGER DEFAULT 0
);
CREATE TABLE IF NOT EXISTS sets (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id TEXT NOT NULL,
    exercise_id INTEGER NOT NULL,
    weight REAL NOT NULL,
    reps INTEGER NOT NULL,
    sets_count INTEGER DEFAULT 1,
    created_at TEXT NOT NULL,
    FOREIGN KEY (exercise_id) REFERENCES exercises(id)
);
CREATE TABLE IF NOT EXISTS meals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id TEXT NOT NULL,
    name TEXT NOT NULL,
    kcal REAL NOT NULL,
    protein REAL DEFAULT 0,
    fat REAL DEFAULT 0,
    carbs REAL DEFAULT 0,
    price REAL DEFAULT 0,
    created_at TEXT NOT NULL
);
"""

DEFAULT_EXERCISES = [
    ("Жим штанги лёжа", "Грудь"),
    ("Жим гантелей лёжа", "Грудь"),
    ("Жим в тренажёре сидя", "Грудь"),
    ("Разводка гантелей", "Грудь"),
    ("Сведение в кроссовере", "Грудь"),
    ("Отжимания на брусьях", "Грудь"),
    ("Тяга штанги в наклоне", "Спина"),
    ("Тяга верхнего блока", "Спина"),
    ("Тяга горизонтального блока", "Спина"),
    ("Становая тяга", "Спина"),
    ("Подтягивания", "Спина"),
    ("Тяга гантели одной рукой", "Спина"),
    ("Приседания со штангой", "Ноги"),
    ("Жим ногами в тренажёре", "Ноги"),
    ("Разгибание ног в тренажёре", "Ноги"),
    ("Сгибание ног в тренажёре", "Ноги"),
    ("Выпады с гантелями", "Ноги"),
    ("Подъём на носки в тренажёре", "Ноги"),
    ("Жим штанги стоя", "Плечи"),
    ("Махи гантелями в стороны", "Плечи"),
    ("Тяга к подбородку", "Плечи"),
    ("Разведение в тренажёре Peck-Deck", "Плечи"),
    ("Сгибание рук со штангой", "Руки"),
    ("Сгибание рук на скамье Скотта", "Руки"),
    ("Французский жим лёжа", "Руки"),
    ("Разгибание рук на блоке", "Руки"),
    ("Скручивания на пресс", "Пресс"),
    ("Подъём ног в висе", "Пресс"),
    ("Планка", "Пресс"),
    ("Гребной тренажёр", "Кардио"),
    ("Беговая дорожка", "Кардио"),
    ("Велотренажёр", "Кардио"),
    ("Эллиптический тренажёр", "Кардио"),
]


def _build_db(path):
    db = sqlite3.connect(path)
    db.executescript(SCHEMA)
    cur = db.execute("SELECT COUNT(*) FROM exercises")
    if cur.fetchone()[0] == 0:
        db.executemany(
            "INSERT INTO exercises (name, group_name, is_custom) VALUES (?, ?, 0)",
            DEFAULT_EXERCISES,
        )
    db.commit()
    db.close()


REQUIRED_TABLES = {"profiles", "users", "exercises", "sets", "meals", "login_attempts"}


def init_db():
    needs_rebuild = False
    try:
        db = sqlite3.connect(DB_PATH)
        check = db.execute("PRAGMA integrity_check").fetchone()
        existing = {
            r[0]
            for r in db.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        db.close()
        if not check or check[0] != "ok":
            needs_rebuild = True
        elif not REQUIRED_TABLES.issubset(existing):
            needs_rebuild = True
    except sqlite3.Error:
        needs_rebuild = True

    if needs_rebuild:
        for suffix in ("", "-wal", "-shm"):
            src = DB_PATH + suffix
            if os.path.exists(src):
                try:
                    os.replace(src, DB_PATH + ".old" + suffix)
                except OSError:
                    os.remove(src)

    _build_db(DB_PATH)


@app.errorhandler(Exception)
def handle_error(exc):
    if isinstance(exc, HTTPException):
        return exc
    return jsonify({"error": f"{type(exc).__name__}: {exc}"}), 500


def now():
    return datetime.now().isoformat(timespec="seconds")


def calc_energy(p):
    weight = float(p["weight"])
    height = float(p["height"])
    age = float(p["age"])
    sex = p.get("sex", "m")
    activity = float(p.get("activity", 1.375))
    goal = p.get("goal", "maintain")

    if sex == "m":
        bmr = 10 * weight + 6.25 * height - 5 * age + 5
    else:
        bmr = 10 * weight + 6.25 * height - 5 * age - 161

    tdee = bmr * activity
    if goal == "cut":
        target = tdee * 0.8
    elif goal == "bulk":
        target = tdee * 1.12
    else:
        target = tdee

    if goal == "cut":
        protein_per_kg, fat_per_kg = 2.2, 0.8
    elif goal == "bulk":
        protein_per_kg, fat_per_kg = 1.8, 1.0
    else:
        protein_per_kg, fat_per_kg = 2.0, 0.9

    protein = protein_per_kg * weight
    fat = fat_per_kg * weight
    carbs = max(0.0, (target - protein * 4 - fat * 9) / 4)

    return {
        "bmr": round(bmr),
        "tdee": round(tdee),
        "target": round(target),
        "protein": round(protein),
        "fat": round(fat),
        "carbs": round(carbs),
    }


@app.get("/")
def index():
    return send_from_directory(STATIC_DIR, "index.html")


@app.get("/api/health")
def health():
    db = get_db()
    db.execute("SELECT 1").fetchone()
    return jsonify({"ok": True, "data_dir": DATA_DIR, "db": DB_PATH})


@app.get("/static/<path:path>")
def static_files(path):
    return send_from_directory(STATIC_DIR, path)


@app.post("/api/profile")
def save_profile():
    data = request.get_json(force=True) or {}
    user_id = str(data.get("user_id") or "local")
    fields = ("sex", "age", "height", "weight", "activity", "goal", "budget")
    db = get_db()
    row = db.execute("SELECT * FROM profiles WHERE user_id=?", (user_id,)).fetchone()
    values = {}
    for f in fields:
        if f in data and data[f] not in (None, ""):
            values[f] = data[f]
        elif row is not None:
            values[f] = row[f]
    db.execute(
        """INSERT INTO profiles (user_id, sex, age, height, weight, activity, goal, budget, updated_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
           ON CONFLICT(user_id) DO UPDATE SET
             sex=excluded.sex, age=excluded.age, height=excluded.height,
             weight=excluded.weight, activity=excluded.activity,
             goal=excluded.goal, budget=excluded.budget, updated_at=excluded.updated_at""",
        (
            user_id,
            values.get("sex", "m"),
            values.get("age"),
            values.get("height"),
            values.get("weight"),
            values.get("activity", 1.375),
            values.get("goal", "maintain"),
            values.get("budget"),
            now(),
        ),
    )
    db.commit()
    saved = db.execute("SELECT * FROM profiles WHERE user_id=?", (user_id,)).fetchone()
    result = dict(saved)
    try:
        result["energy"] = calc_energy(result)
    except (TypeError, ValueError):
        result["energy"] = None
    return jsonify(result)


@app.get("/api/profile")
def get_profile():
    user_id = str(request.args.get("user_id") or "local")
    db = get_db()
    row = db.execute("SELECT * FROM profiles WHERE user_id=?", (user_id,)).fetchone()
    if row is None:
        return jsonify(None)
    result = dict(row)
    try:
        result["energy"] = calc_energy(result)
    except (TypeError, ValueError):
        result["energy"] = None
    return jsonify(result)


ALLOWED_USERS = {"karoline", "slava", "vano"}
MAX_ATTEMPTS = 5
WINDOW_SECONDS = 600


def validate_code(user_id, code):
    if user_id not in ALLOWED_USERS:
        return "Неизвестный профиль"
    if not code.isdigit() or len(code) != 4:
        return "Код — 4 цифры"
    return None


def too_many_attempts(db, user_id):
    import time

    cutoff = time.time() - WINDOW_SECONDS
    row = db.execute(
        "SELECT COUNT(*) FROM login_attempts WHERE user_id=? AND ts>? AND ok=0",
        (user_id, cutoff),
    ).fetchone()
    return row[0] >= MAX_ATTEMPTS


def log_attempt(db, user_id, ok):
    import time

    db.execute(
        "INSERT INTO login_attempts (user_id, ts, ok) VALUES (?, ?, ?)",
        (user_id, time.time(), 1 if ok else 0),
    )
    db.execute(
        "DELETE FROM login_attempts WHERE ts < ?",
        (time.time() - 86400,),
    )


@app.get("/api/auth/status")
def auth_status():
    db = get_db()
    rows = db.execute("SELECT user_id FROM users").fetchall()
    return jsonify({r["user_id"]: True for r in rows})


@app.post("/api/auth/login")
def auth_login():
    data = request.get_json(force=True) or {}
    user_id = str(data.get("user_id") or "").strip().lower()
    code = str(data.get("code") or "").strip()
    err = validate_code(user_id, code)
    if err:
        return jsonify({"error": err}), 400

    db = get_db()
    if too_many_attempts(db, user_id):
        return jsonify({"error": "Слишком много попыток. Подождите 10 минут"}), 429

    row = db.execute("SELECT code FROM users WHERE user_id=?", (user_id,)).fetchone()
    if row is None:
        db.execute(
            "INSERT INTO users (user_id, code, created_at, code_updated_at) VALUES (?, ?, ?, ?)",
            (user_id, code, now(), now()),
        )
        log_attempt(db, user_id, True)
        db.commit()
        return jsonify({"ok": True, "created": True})

    if row["code"] != code:
        log_attempt(db, user_id, False)
        db.commit()
        return jsonify({"error": "Неверный код"}), 401

    log_attempt(db, user_id, True)
    db.commit()
    return jsonify({"ok": True, "created": False})


@app.post("/api/auth/change-code")
def change_code():
    data = request.get_json(force=True) or {}
    user_id = str(data.get("user_id") or "").strip().lower()
    old = str(data.get("old_code") or "").strip()
    new = str(data.get("new_code") or "").strip()

    err = validate_code(user_id, new)
    if err:
        return jsonify({"error": "Новый код — 4 цифры"}), 400

    db = get_db()
    if too_many_attempts(db, user_id):
        return jsonify({"error": "Слишком много попыток. Подождите 10 минут"}), 429

    row = db.execute("SELECT code FROM users WHERE user_id=?", (user_id,)).fetchone()
    if row is None:
        return jsonify({"error": "Профиль ещё не создан"}), 404
    if row["code"] != old:
        log_attempt(db, user_id, False)
        db.commit()
        return jsonify({"error": "Текущий код неверный"}), 401
    if old == new:
        return jsonify({"error": "Новый код совпадает со старым"}), 400

    db.execute(
        "UPDATE users SET code=?, code_updated_at=? WHERE user_id=?",
        (new, now(), user_id),
    )
    log_attempt(db, user_id, True)
    db.commit()
    return jsonify({"ok": True})


@app.get("/api/exercises")
def list_exercises():
    db = get_db()
    rows = db.execute(
        "SELECT id, name, group_name FROM exercises ORDER BY group_name, name"
    ).fetchall()
    groups = {}
    for r in rows:
        groups.setdefault(r["group_name"], []).append({"id": r["id"], "name": r["name"]})
    return jsonify([{"group": k, "items": v} for k, v in groups.items()])


@app.post("/api/exercises")
def add_exercise():
    data = request.get_json(force=True) or {}
    name = (data.get("name") or "").strip()
    group_name = (data.get("group_name") or "Другое").strip()
    if not name:
        return jsonify({"error": "Нужно название тренажёра"}), 400
    db = get_db()
    try:
        cur = db.execute(
            "INSERT INTO exercises (name, group_name, is_custom) VALUES (?, ?, 1)",
            (name, group_name),
        )
        db.commit()
    except sqlite3.IntegrityError:
        return jsonify({"error": "Такой тренажёр уже есть"}), 409
    return jsonify({"id": cur.lastrowid, "name": name, "group_name": group_name})


@app.post("/api/sets")
def add_set():
    data = request.get_json(force=True) or {}
    user_id = str(data.get("user_id") or "local")
    try:
        exercise_id = int(data["exercise_id"])
        weight = float(data["weight"])
        reps = int(data["reps"])
    except (KeyError, TypeError, ValueError):
        return jsonify({"error": "Нужны тренажёр, вес и повторения"}), 400
    sets_count = int(data.get("sets_count") or 1)
    created_at = data.get("created_at") or now()
    db = get_db()
    db.execute(
        "INSERT INTO sets (user_id, exercise_id, weight, reps, sets_count, created_at) VALUES (?, ?, ?, ?, ?, ?)",
        (user_id, exercise_id, weight, reps, sets_count, created_at),
    )
    db.commit()
    return jsonify(recent_sets(user_id, exercise_id, 5))


def recent_sets(user_id, exercise_id, limit=5):
    db = get_db()
    rows = db.execute(
        "SELECT id, weight, reps, sets_count, created_at FROM sets WHERE user_id=? AND exercise_id=? ORDER BY id DESC LIMIT ?",
        (user_id, exercise_id, limit),
    ).fetchall()
    return [dict(r) for r in rows]


@app.get("/api/sets")
def get_sets():
    user_id = str(request.args.get("user_id") or "local")
    exercise_id = request.args.get("exercise_id", type=int)
    db = get_db()
    if exercise_id:
        rows = db.execute(
            "SELECT id, weight, reps, sets_count, created_at FROM sets WHERE user_id=? AND exercise_id=? ORDER BY id DESC LIMIT 50",
            (user_id, exercise_id),
        ).fetchall()
        return jsonify([dict(r) for r in rows])

    rows = db.execute(
        """SELECT s.id, s.weight, s.reps, s.sets_count, s.created_at, e.name
           FROM sets s JOIN exercises e ON e.id = s.exercise_id
           WHERE s.user_id=? ORDER BY s.id DESC LIMIT 100""",
        (user_id,),
    ).fetchall()
    return jsonify([dict(r) for r in rows])


@app.get("/api/sets/summary")
def sets_summary():
    user_id = str(request.args.get("user_id") or "local")
    db = get_db()
    rows = db.execute(
        """SELECT e.name, MAX(s.weight) AS max_weight, MAX(s.weight * (1 + s.reps / 30.0)) AS best_1rm,
                  SUM(s.weight * s.reps * s.sets_count) AS volume
           FROM sets s JOIN exercises e ON e.id = s.exercise_id
           WHERE s.user_id=? GROUP BY e.id ORDER BY max_weight DESC""",
        (user_id,),
    ).fetchall()
    return jsonify([
        {
            "name": r["name"],
            "max_weight": round(r["max_weight"], 1),
            "best_1rm": round(r["best_1rm"], 1),
            "volume": round(r["volume"]),
        }
        for r in rows
    ])


@app.get("/api/meals")
def get_meals():
    user_id = str(request.args.get("user_id") or "local")
    day = request.args.get("day") or datetime.now().strftime("%Y-%m-%d")
    db = get_db()
    rows = db.execute(
        "SELECT * FROM meals WHERE user_id=? AND date(created_at)=? ORDER BY id DESC",
        (user_id, day),
    ).fetchall()
    return jsonify([dict(r) for r in rows])


@app.post("/api/meals")
def add_meal():
    data = request.get_json(force=True) or {}
    user_id = str(data.get("user_id") or "local")
    name = (data.get("name") or "").strip()
    if not name:
        return jsonify({"error": "Нужно название продукта"}), 400
    try:
        kcal = float(data.get("kcal") or 0)
    except (TypeError, ValueError):
        return jsonify({"error": "Калории должны быть числом"}), 400
    db = get_db()
    db.execute(
        """INSERT INTO meals (user_id, name, kcal, protein, fat, carbs, price, created_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            user_id,
            name,
            kcal,
            float(data.get("protein") or 0),
            float(data.get("fat") or 0),
            float(data.get("carbs") or 0),
            float(data.get("price") or 0),
            now(),
        ),
    )
    db.commit()
    return jsonify({"ok": True})


@app.delete("/api/meals/<int:meal_id>")
def delete_meal(meal_id):
    db = get_db()
    db.execute("DELETE FROM meals WHERE id=?", (meal_id,))
    db.commit()
    return jsonify({"ok": True})


@app.get("/api/meals/summary")
def meals_summary():
    user_id = str(request.args.get("user_id") or "local")
    day = request.args.get("day") or datetime.now().strftime("%Y-%m-%d")
    db = get_db()
    row = db.execute(
        """SELECT COALESCE(SUM(kcal),0) kcal, COALESCE(SUM(protein),0) protein,
                  COALESCE(SUM(fat),0) fat, COALESCE(SUM(carbs),0) carbs,
                  COALESCE(SUM(price),0) price
           FROM meals WHERE user_id=? AND date(created_at)=?""",
        (user_id, day),
    ).fetchone()
    return jsonify({k: round(row[k], 1) for k in row.keys()})


@app.get("/api/export")
def export_all():
    user_id = str(request.args.get("user_id") or "local")
    db = get_db()
    prof = db.execute("SELECT * FROM profiles WHERE user_id=?", (user_id,)).fetchone()
    sets = db.execute(
        """SELECT e.name, s.weight, s.reps, s.sets_count, s.created_at
           FROM sets s JOIN exercises e ON e.id = s.exercise_id
           WHERE s.user_id=? ORDER BY s.id""",
        (user_id,),
    ).fetchall()
    meals = db.execute(
        "SELECT name, kcal, protein, fat, carbs, price, created_at FROM meals WHERE user_id=? ORDER BY id",
        (user_id,),
    ).fetchall()
    return jsonify({
        "user_id": user_id,
        "profile": dict(prof) if prof else None,
        "sets": [dict(r) for r in sets],
        "meals": [dict(r) for r in meals],
    })


if __name__ == "__main__":
    init_db()
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port, debug=False)
