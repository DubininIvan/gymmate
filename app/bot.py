import json
import os
import urllib.parse
import urllib.request

TOKEN = os.environ.get("BOT_TOKEN", "")
APP_URL = os.environ.get("APP_URL", "").rstrip("/")
API = f"https://api.telegram.org/bot{TOKEN}"

TEXT_NEW = (
    "🏋️ *GymMate* — дневник тренировок и питания.\n\n"
    "Внутри: расчёт калорий и БЖУ, запись весов по тренажёрам, "
    "рекомендации по питанию с учётом бюджета.\n\n"
    "Нажмите кнопку ниже, чтобы открыть."
)
TEXT_BACK = "Приложение открывается кнопкой ниже 👇"
TEXT_OTHER = "Пользуйтесь кнопкой «Открыть GymMate» ниже."


def call(method, payload=None, timeout=60):
    data = json.dumps(payload or {}).encode("utf-8")
    req = urllib.request.Request(
        f"{API}/{method}",
        data=data,
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def keyboard():
    return {
        "keyboard": [
            [{"text": "Открыть GymMate", "web_app": {"url": APP_URL}}],
        ],
        "resize_keyboard": True,
        "is_persistent": True,
    }


def send(chat_id, text, with_kb=True):
    payload = {"chat_id": chat_id, "text": text, "parse_mode": "Markdown"}
    if with_kb:
        payload["reply_markup"] = keyboard()
    try:
        call("sendMessage", payload)
    except Exception as exc:
        print("sendMessage failed:", exc, flush=True)


def handle(update):
    msg = update.get("message")
    if not msg:
        return
    chat_id = msg["chat"]["id"]
    text = (msg.get("text") or "").strip()

    if not APP_URL:
        send(chat_id, "⚠️ Приложение ещё не настроено: не задан адрес APP_URL.", with_kb=False)
        return

    if text.startswith("/start"):
        send(chat_id, TEXT_NEW)
    elif text.startswith("/help"):
        send(chat_id, TEXT_NEW)
    else:
        send(chat_id, TEXT_OTHER)


def main():
    if not TOKEN:
        raise SystemExit("Не задан BOT_TOKEN")

    try:
        me = call("getMe")
        print("bot:", me["result"].get("username"), flush=True)
    except Exception as exc:
        raise SystemExit(f"Неверный токен или нет сети: {exc}")

    try:
        call("setMyCommands", {
            "commands": [
                {"command": "start", "description": "Открыть приложение"},
                {"command": "help", "description": "Помощь"},
            ]
        })
    except Exception as exc:
        print("setMyCommands:", exc, flush=True)

    offset = None
    print("polling started", flush=True)
    while True:
        params = {"timeout": 30}
        if offset is not None:
            params["offset"] = offset
        try:
            res = call("getUpdates", params, timeout=70)
        except Exception as exc:
            print("getUpdates:", exc, flush=True)
            continue

        for upd in res.get("result", []):
            offset = upd["update_id"] + 1
            try:
                handle(upd)
            except Exception as exc:
                print("handle:", exc, flush=True)


if __name__ == "__main__":
    main()
