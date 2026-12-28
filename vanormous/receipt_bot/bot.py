"""Telegram-бот на aiogram 3 для проверки PDF-чеков на признаки подделки.

Запуск:
    export BOT_TOKEN=...   # или файл .env рядом с bot.py
    python bot.py

Бот принимает PDF-документы, анализирует их через analyzer.analyze_pdf()
(в отдельном потоке, чтобы не блокировать event loop) и присылает отчёт
на русском языке. Токен в логах маскируется.
"""

from __future__ import annotations

import asyncio
import io
import logging
import os
import re
import sys
from dataclasses import dataclass, field

from dotenv import dotenv_values

try:
    from aiogram import Bot, Dispatcher, F
    from aiogram.client.default import DefaultBotProperties
    from aiogram.enums import ChatAction
    from aiogram.exceptions import TelegramNetworkError, TelegramUnauthorizedError
    from aiogram.filters import Command, CommandStart
    from aiogram.types import Message
    AIOGRAM_IMPORT_ERROR = None
except Exception as exc:  # pragma: no cover - зависит от окружения
    AIOGRAM_IMPORT_ERROR = exc
    Bot = Dispatcher = F = None  # type: ignore[assignment]
    Command = CommandStart = None  # type: ignore[assignment]
    Message = object  # type: ignore[assignment,misc]
    ChatAction = DefaultBotProperties = None  # type: ignore[assignment]
    TelegramNetworkError = TelegramUnauthorizedError = Exception  # type: ignore[assignment,misc]

from .analyzer import (
    MAX_FILE_SIZE,
    VERSION,
    analyze_pdf,
    format_report,
    format_short_report,
    split_message,
)

logger = logging.getLogger("receipt_bot")

HELP_TEXT = (
    "🔎 Бот проверяет PDF-чеки банков на признаки подделки.\n\n"
    "Как пользоваться:\n"
    "1. Пришлите PDF-файл чека как документ (не фото, не сжатое фото).\n"
    "2. Бот выполнит технический анализ: структура PDF, метаданные, шрифты, "
    "текстовый слой и рендер, реквизиты и арифметика, QR-код.\n"
    "3. Бот пришлёт короткий ответ: вероятности оригинала и подделки и 2–3 "
    "главных пункта, на что обратить внимание.\n\n"
    "Ограничения:\n"
    "• только PDF, размер до 20 МБ;\n"
    "• если чек — скан (картинка без текста), часть проверок недоступна, "
    "об этом будет указано в отчёте;\n"
    "• результат — технический анализ, а не юридическое заключение. "
    "Окончательную проверку делайте через банк или ФНС (receipt.nalog.ru).\n\n"
    "Команды:\n"
    "/start — запуск\n"
    "/help — помощь"
)

START_TEXT = (
    "👋 Привет! Я проверяю PDF-чеки на признаки подделки.\n"
    "Пришлите PDF-документ чека — пришлю короткий ответ: вероятность оригинала "
    "и подделки и главное, на что обратить внимание.\n\n"
    "Подробнее — /help."
)

TOKEN_PLACEHOLDER_HINTS = ("replace_with", "your_token", "токен", "<", ">", "xxx")


# ---------------------------------------------------------------------------
# Конфигурация
# ---------------------------------------------------------------------------

@dataclass
class BotConfig:
    token: str = ""
    allowed_user_ids: set = field(default_factory=set)
    verify_qr_url: bool = True
    log_level: str = "INFO"

    @property
    def token_configured(self) -> bool:
        return is_valid_token(self.token)


def is_valid_token(token: str | None) -> bool:
    if not token:
        return False
    token = token.strip()
    low = token.lower()
    if any(hint in low for hint in TOKEN_PLACEHOLDER_HINTS):
        return False
    return bool(re.match(r"^\d{6,}:[A-Za-z0-9_-]{20,}$", token))


def load_config(env_file: str | None = None) -> BotConfig:
    """Чтение настроек из переменных окружения и файла .env.

    Переменные окружения имеют приоритет над .env. Файл .env читается без
    изменения os.environ (dotenv_values), поэтому вызов не загрязняет процесс.
    """
    env_path = env_file or os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")
    file_values: dict = {}
    if os.path.exists(env_path):
        try:
            file_values = {k: v for k, v in dotenv_values(env_path).items() if v is not None}
        except Exception as exc:  # некорректный .env не должен ронять запуск
            logging.getLogger("receipt_bot").warning("Не удалось прочитать %s: %s", env_path, exc)
            file_values = {}

    def get(name: str, default: str = "") -> str:
        env_val = os.environ.get(name)
        if env_val is not None and env_val.strip() != "":
            return env_val.strip()
        return (file_values.get(name) or default).strip()

    token = get("RECEIPT_BOT_TOKEN") or get("BOT_TOKEN")
    allowed_raw = get("RECEIPT_BOT_ALLOWED_USER_IDS") or get("ALLOWED_USER_IDS")
    allowed = set()
    for part in re.split(r"[,\s]+", allowed_raw):
        if part.strip().isdigit():
            allowed.add(int(part.strip()))
    qr_check_raw = get("VERIFY_QR_LINKS", "1").lower()
    verify_qr = qr_check_raw not in ("0", "false", "no", "off", "нет")
    level = (get("LOG_LEVEL", "INFO") or "INFO").upper()
    return BotConfig(token=token, allowed_user_ids=allowed, verify_qr_url=verify_qr, log_level=level)


# ---------------------------------------------------------------------------
# Логирование без утечки токена
# ---------------------------------------------------------------------------

class TokenRedactionFilter(logging.Filter):
    """Маскирует токен бота в лог-записях (в т.ч. в URL запросов aiogram)."""

    def __init__(self, token: str):
        super().__init__()
        self._secrets = [s for s in {token, token.split(":")[-1] if token else ""} if s and len(s) > 8]

    def _redact(self, value):
        if isinstance(value, str):
            for secret in self._secrets:
                if secret in value:
                    value = value.replace(secret, "***TOKEN***")
            return value
        if isinstance(value, tuple):
            return tuple(self._redact(v) for v in value)
        if isinstance(value, list):
            return [self._redact(v) for v in value]
        if isinstance(value, dict):
            return {self._redact(k): self._redact(v) for k, v in value.items()}
        return value

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            record.msg = self._redact(record.msg)
            if record.args:
                record.args = self._redact(record.args)
        except Exception:
            pass
        return True


def setup_logging(level: str = "INFO", token: str = "") -> None:
    root = logging.getLogger()
    root.setLevel(getattr(logging, level.upper(), logging.INFO))
    if not any(isinstance(h, logging.StreamHandler) for h in root.handlers):
        handler = logging.StreamHandler(sys.stderr)
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
        root.addHandler(handler)
    redactor = TokenRedactionFilter(token)
    for handler in root.handlers:
        handler.addFilter(redactor)
    # aiogram на DEBUG пишет URL запросов (с токеном) — не включаем его болтливость
    logging.getLogger("aiogram.event").setLevel(logging.WARNING)


# ---------------------------------------------------------------------------
# Обработка PDF (без зависимости от Telegram — удобно тестировать)
# ---------------------------------------------------------------------------

async def analyze_bytes_async(data: bytes, filename: str, verify_qr_url: bool = True):
    """Анализ PDF в отдельном потоке, чтобы не блокировать event loop."""
    return await asyncio.to_thread(analyze_pdf, data, filename, verify_qr_url)


def validate_document(meta: dict, data: bytes) -> str | None:
    """Проверка присланного документа. Возвращает текст ошибки или None."""
    filename = (meta.get("file_name") or "").strip()
    mime = (meta.get("mime_type") or "").lower()
    size = meta.get("file_size")
    if size is not None and size > MAX_FILE_SIZE:
        return (f"❌ Файл слишком большой ({size / (1024 * 1024):.1f} МБ). "
                f"Максимум — 20 МБ (ограничение Telegram Bot API).")
    if size is not None and size == 0:
        return "❌ Файл пустой."
    if not (filename.lower().endswith(".pdf") or mime in ("application/pdf", "application/x-pdf")):
        return ("❌ Принимаю только PDF-файлы чеков. Пришлите документ с расширением .pdf "
                "(как файл, а не как фото).")
    if data[:1024].find(b"%PDF-") < 0:
        return ("❌ Файл не является PDF (не найден заголовок %PDF-). "
                "Возможно, файл повреждён или переименован.")
    return None


def describe_analysis_problem(exc: Exception) -> str:
    return (f"❌ Не удалось обработать файл: {type(exc).__name__}: {exc}\n"
            "Попробуйте пересохранить PDF или прислать другой файл.")


# ---------------------------------------------------------------------------
# Telegram-хендлеры
# ---------------------------------------------------------------------------

def create_dispatcher(config: BotConfig):
    if AIOGRAM_IMPORT_ERROR is not None:
        raise RuntimeError(f"aiogram не установлен: {AIOGRAM_IMPORT_ERROR}")
    dp = Dispatcher()

    def _allowed(message: Message) -> bool:
        if not config.allowed_user_ids:
            return True
        user = message.from_user
        return bool(user and user.id in config.allowed_user_ids)

    @dp.message(CommandStart())
    async def cmd_start(message: Message) -> None:
        if not _allowed(message):
            await message.answer("⛔ Доступ к боту ограничен.")
            return
        await message.answer(START_TEXT)

    @dp.message(Command("help"))
    async def cmd_help(message: Message) -> None:
        if not _allowed(message):
            await message.answer("⛔ Доступ к боту ограничен.")
            return
        await message.answer(HELP_TEXT)

    @dp.message(F.document)
    async def handle_document(message: Message, bot: Bot) -> None:
        if not _allowed(message):
            await message.answer("⛔ Доступ к боту ограничен.")
            return
        doc = message.document
        filename = doc.file_name or "receipt.pdf"
        meta = {"file_name": doc.file_name, "mime_type": doc.mime_type, "file_size": doc.file_size}
        size = doc.file_size or 0
        if size > MAX_FILE_SIZE:
            await message.answer(
                f"❌ Файл слишком большой ({size / (1024 * 1024):.1f} МБ). "
                "Максимум — 20 МБ (ограничение Telegram Bot API).")
            return
        if not ((filename.lower().endswith(".pdf")) or
                (doc.mime_type or "").lower() in ("application/pdf", "application/x-pdf")):
            await message.answer("❌ Принимаю только PDF-файлы чеков (расширение .pdf). "
                                 "Фото и сканы в виде картинок не поддерживаются.")
            return

        await bot.send_chat_action(message.chat.id, ChatAction.TYPING)
        status = await message.answer(f"⏳ Проверяю «{filename}»…")
        logger.info("Получен документ: file_name=%s, size=%s, user_id=%s",
                    filename, size, message.from_user.id if message.from_user else None)
        try:
            buf = io.BytesIO()
            await bot.download(doc, destination=buf)
            data = buf.getvalue()
            error = validate_document(meta, data)
            if error:
                await status.edit_text(error)
                return
            result = await analyze_bytes_async(data, filename, verify_qr_url=config.verify_qr_url)
            report = format_short_report(result)
            chunks = split_message(report, limit=4000)
            await status.edit_text(chunks[0], disable_web_page_preview=True)
            for chunk in chunks[1:]:
                await message.answer(chunk, disable_web_page_preview=True)
            logger.info("Готово: %s | %s | риск %s/100 (оригинал %s%%, подделка %s%%) | %.2f c",
                        filename, result.verdict, result.score,
                        result.original_probability, result.fake_probability,
                        result.duration_s)
        except Exception as exc:  # noqa: BLE001 - любая ошибка должна вернуться пользователю
            logger.exception("Ошибка при обработке документа %s", filename)
            try:
                await status.edit_text(describe_analysis_problem(exc))
            except Exception:
                await message.answer(describe_analysis_problem(exc))

    @dp.message()
    async def handle_other(message: Message) -> None:
        if not _allowed(message):
            await message.answer("⛔ Доступ к боту ограничен.")
            return
        await message.answer("Пришлите PDF-файл чека как документ (📎 → PDF). "
                             "Подробнее — /help.")

    return dp


async def run_bot(config: BotConfig, handle_signals: bool = True, status: dict | None = None) -> int:
    """Запуск long polling. Возвращает код выхода.

    handle_signals=False нужен при запуске в фоновом потоке (например, внутри
    Flask-сервера на Render): установка обработчиков сигналов из не-главного
    потока недопустима. status — необязательный словарь для диагностики.
    """
    if status is not None:
        status["stage"] = "starting"
        status["last_error"] = ""
    if AIOGRAM_IMPORT_ERROR is not None:
        if status is not None:
            status["last_error"] = "aiogram_import_error"
        print(f"❌ aiogram не установлен: {AIOGRAM_IMPORT_ERROR}. "
              "Установите зависимости: pip install -r requirements.txt", file=sys.stderr)
        return 2
    if not is_valid_token(config.token):
        if status is not None:
            status["last_error"] = "token_invalid"
        print(
            "❌ BOT_TOKEN не задан или имеет неверный формат.\n"
            "1. Создайте файл .env рядом с bot.py (скопируйте .env.example).\n"
            "2. Укажите в нём токен от @BotFather: BOT_TOKEN=123456789:AA...\n"
            "3. Запустите: python bot.py\n"
            "Бот не запущен — обращений к Telegram не было.",
            file=sys.stderr,
        )
        return 1

    bot = Bot(token=config.token, default=DefaultBotProperties(parse_mode=None))
    dp = create_dispatcher(config)
    try:
        if status is not None:
            status["stage"] = "connecting"
        me = await bot.get_me()
        if status is not None:
            status["stage"] = "polling"
            status["username"] = me.username or ""
            status["bot_id"] = me.id
        logger.info("Бот запущен: @%s (id=%s). Long polling...", me.username, me.id)
        await dp.start_polling(bot, handle_signals=handle_signals)
    except TelegramUnauthorizedError:
        if status is not None:
            status["last_error"] = "token_rejected"
        print("❌ Токен отклонён Telegram (Unauthorized). Проверьте BOT_TOKEN в .env.", file=sys.stderr)
        return 1
    except TelegramNetworkError as exc:
        if status is not None:
            status["last_error"] = "telegram_network_error"
        print(f"❌ Нет связи с Telegram API: {exc}. Проверьте интернет/прокси и повторите запуск.",
              file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        logger.info("Остановка бота (Ctrl+C).")
    finally:
        try:
            await bot.session.close()
        except Exception:
            pass
        if status is not None:
            status["stage"] = "stopped"
    return 0


def main() -> int:
    config = load_config()
    setup_logging(config.log_level, config.token)
    try:
        return asyncio.run(run_bot(config))
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    sys.exit(main())
